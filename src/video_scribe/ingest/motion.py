"""Motion analysis, perceptual hashing, SSIM, FFT scroll tracking, and O(1) keyframe detector."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

import cv2
import numpy as np

from video_scribe.config import IngestConfig
from video_scribe.ingest.roi import compute_denoised_diff_ratio
from video_scribe.schemas.video import (
    DetectorCheckpoint,
    FrameTriggerKind,
    MotionMode,
    ROIBox,
)


@dataclass(slots=True)
class SelectedKeyframeCandidate:
    frame_index: int
    timestamp_sec: float
    trigger_kind: FrameTriggerKind
    sharpness: float
    scroll_dy_from_prev: float   # scan-res pixels (dy > 0 = scrolled down)
    virtual_y: float             # scan-res cumulative coordinate
    overlap_ratio_est: float
    dhash_hex: str


@dataclass(slots=True)
class _BufferedFrame:
    frame_index: int
    timestamp_sec: float
    content_gray: np.ndarray
    dhash: int
    sharpness: float
    virtual_y: float


@dataclass(slots=True)
class _PendingFlip:
    start_ts: float
    last_moving_ts: float
    best_frame: _BufferedFrame
    trigger_kind: FrameTriggerKind


def _to_gray_2d(gray_img: np.ndarray) -> np.ndarray:
    if gray_img.ndim == 2:
        return gray_img
    if gray_img.ndim == 3 and gray_img.shape[2] == 1:
        return gray_img[:, :, 0]
    if gray_img.ndim == 3 and gray_img.shape[2] >= 3:
        return cv2.cvtColor(gray_img[:, :, :3], cv2.COLOR_BGR2GRAY)
    raise ValueError(f"Expected 2D grayscale image, got shape {gray_img.shape}")


def compute_dhash(gray_img: np.ndarray, hash_size: int = 8) -> int:
    """Compute horizontal difference hash (64-bit integer for hash_size=8)."""
    if hash_size <= 0:
        raise ValueError("hash_size must be positive")
    img = _to_gray_2d(gray_img)
    if img.size == 0:
        return 0
    resized = cv2.resize(img, (hash_size + 1, hash_size), interpolation=cv2.INTER_AREA)
    diff = resized[:, 1:] > resized[:, :-1]
    hash_val = 0
    for bit in diff.flatten():
        hash_val = (hash_val << 1) | int(bool(bit))
    return hash_val


def dhash_to_hex(hash_val: int) -> str:
    """Format an integer dHash into a 16-char lowercase hex string."""
    return f"{hash_val & ((1 << 64) - 1):016x}"


def hamming_distance(a: int, b: int) -> int:
    """Return Hamming distance between two integer hashes."""
    return (a ^ b).bit_count()


def compute_sharpness(gray_img: np.ndarray) -> float:
    """Estimate frame sharpness via Laplacian variance."""
    img = _to_gray_2d(gray_img)
    if img.size == 0:
        return 0.0
    lap = cv2.Laplacian(img, cv2.CV_64F)
    return float(lap.var())


def compute_ssim(img_a: np.ndarray, img_b: np.ndarray) -> float:
    """Compute vectorized structural similarity (SSIM) over [0, 255] grayscale images."""
    a = _to_gray_2d(img_a)
    b = _to_gray_2d(img_b)
    if a.shape != b.shape:
        raise ValueError(f"SSIM shape mismatch: {a.shape} vs {b.shape}")
    if a.size == 0:
        return 1.0

    a_f = a.astype(np.float64)
    b_f = b.astype(np.float64)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2

    h, w = a_f.shape
    k = min(11, h if h % 2 == 1 else h - 1, w if w % 2 == 1 else w - 1)
    if k < 3:
        mu1 = float(np.mean(a_f))
        mu2 = float(np.mean(b_f))
        var1 = float(np.var(a_f))
        var2 = float(np.var(b_f))
        cov12 = float(np.mean((a_f - mu1) * (b_f - mu2)))
        num = (2.0 * mu1 * mu2 + c1) * (2.0 * cov12 + c2)
        den = (mu1 * mu1 + mu2 * mu2 + c1) * (var1 + var2 + c2)
        return float(np.clip(num / den if den > 0 else 1.0, -1.0, 1.0))

    mu1 = cv2.GaussianBlur(a_f, (k, k), 1.5)
    mu2 = cv2.GaussianBlur(b_f, (k, k), 1.5)
    mu1_sq = mu1 * mu1
    mu2_sq = mu2 * mu2
    mu1_mu2 = mu1 * mu2

    sigma1_sq = cv2.GaussianBlur(a_f * a_f, (k, k), 1.5) - mu1_sq
    sigma2_sq = cv2.GaussianBlur(b_f * b_f, (k, k), 1.5) - mu2_sq
    sigma12 = cv2.GaussianBlur(a_f * b_f, (k, k), 1.5) - mu1_mu2

    numerator = (2.0 * mu1_mu2 + c1) * (2.0 * sigma12 + c2)
    denominator = (mu1_sq + mu2_sq + c1) * (sigma1_sq + sigma2_sq + c2)
    ssim_map = np.where(denominator > 1e-12, numerator / np.maximum(denominator, 1e-12), 1.0)
    return float(np.clip(np.mean(ssim_map), -1.0, 1.0))


def _extract_aligned_overlap(
    prev: np.ndarray,
    curr: np.ndarray,
    dx: float,
    dy: float,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Return overlapping slices of (prev, curr) aligned by integer shift (dx, dy)."""
    h, w = prev.shape
    sx = int(round(dx))
    sy = int(round(dy))
    if abs(sx) >= w or abs(sy) >= h:
        return None

    if sy >= 0:
        py0, py1, cy0, cy1 = sy, h, 0, h - sy
    else:
        py0, py1, cy0, cy1 = 0, h + sy, -sy, h

    if sx >= 0:
        px0, px1, cx0, cx1 = sx, w, 0, w - sx
    else:
        px0, px1, cx0, cx1 = 0, w + sx, -sx, w

    if py1 - py0 < 4 or px1 - px0 < 4:
        return None

    return prev[py0:py1, px0:px1], curr[cy0:cy1, cx0:cx1]


def _overlap_ncc(prev: np.ndarray, curr: np.ndarray, dx: float, dy: float) -> float:
    """Compute zero-mean normalized cross-correlation on the spatial overlap region."""
    overlap = _extract_aligned_overlap(prev, curr, dx, dy)
    if overlap is None:
        return -1.0

    slice_a, slice_b = overlap
    patch_a = slice_a.astype(np.float32)
    patch_b = slice_b.astype(np.float32)
    patch_a -= float(patch_a.mean())
    patch_b -= float(patch_b.mean())
    denom = math.sqrt(float(np.sum(patch_a * patch_a)) * float(np.sum(patch_b * patch_b)))
    if denom <= 1e-6:
        return -1.0
    return float(np.sum(patch_a * patch_b) / denom)


def _is_cursor_only_change(abs_diff: np.ndarray, pixel_diff_threshold: int) -> bool:
    """Return True if changed pixels consist solely of 1-2 compact cursor-sized blobs
    (e.g. a 16x16..28x28 moving pointer), rather than thin text lines or content edits.
    """
    h, w = abs_diff.shape
    total_pixels = h * w
    if total_pixels <= 0:
        return True

    mask = (abs_diff > pixel_diff_threshold).astype(np.uint8) * 255
    changed_px = int(np.count_nonzero(mask))
    if changed_px == 0:
        return True
    if changed_px / total_pixels > 0.025:
        return False

    # Close small horizontal/vertical glyph gaps so even short 1px text lines bridge
    # into elongated horizontal bars, while compact cursors remain bounded/isotropic.
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 13), dtype=np.uint8))
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)

    max_cursor_dim = max(24, int(round(0.052 * max(h, w))))
    max_merged_span = 2 * max_cursor_dim + 6
    max_merged_short = int(round(1.25 * max_cursor_dim))
    significant_count = 0
    tiny_area = 0

    for label in range(1, num_labels):
        area = int(stats[label, cv2.CC_STAT_AREA])
        bw = int(stats[label, cv2.CC_STAT_WIDTH])
        bh = int(stats[label, cv2.CC_STAT_HEIGHT])
        if area < 6 and bw < 4 and bh < 4:
            tiny_area += area
            continue

        significant_count += 1
        # A single moving cursor between two frames creates at most 2 blobs
        # (old position + new position), never 3+ independent regions.
        if significant_count > 2:
            return False

        x0 = int(stats[label, cv2.CC_STAT_LEFT])
        y0 = int(stats[label, cv2.CC_STAT_TOP])
        sub_mask = mask[y0 : y0 + bh, x0 : x0 + bw]
        n_sub, _, sub_stats, _ = cv2.connectedComponentsWithStats(sub_mask, connectivity=8)
        non_tiny_sub = 0
        max_sub_dim = 0
        for sub_label in range(1, n_sub):
            sub_area = int(sub_stats[sub_label, cv2.CC_STAT_AREA])
            sub_w = int(sub_stats[sub_label, cv2.CC_STAT_WIDTH])
            sub_h = int(sub_stats[sub_label, cv2.CC_STAT_HEIGHT])
            if sub_area < 6 and sub_w < 4 and sub_h < 4:
                continue
            non_tiny_sub += 1
            max_sub_dim = max(max_sub_dim, sub_w, sub_h)

        # Standard compact cursor silhouette (up to ~25x25 at 480w); reject
        # multi-glyph short text tokens (e.g. "99%", "[x]", "New") which split
        # into 3+ raw connected glyph components.
        if bw <= max_cursor_dim and bh <= max_cursor_dim and non_tiny_sub <= 2:
            continue

        # Two nearby/overlapping cursor positions bridged horizontally, vertically,
        # or diagonally during closing (e.g. 20x20..24x24 moving 10-32px between frames).
        long_side = max(bw, bh)
        short_side = min(bw, bh)
        if (
            long_side <= max_merged_span
            and short_side >= 10
            and short_side <= max_merged_short
            and (long_side / max(1, short_side)) <= 3.0
            and 1 <= non_tiny_sub <= 2
            and max_sub_dim <= max_merged_span
        ):
            continue

        return False

    return (tiny_area / total_pixels) <= 0.002


def estimate_vertical_scroll(
    prev_gray: np.ndarray,
    curr_gray: np.ndarray,
) -> tuple[float, float, float]:
    """Return (dx, dy, confidence) in scan-res pixels where dy > 0 means viewport
    scrolled downward (exposing new content at bottom)."""
    prev = _to_gray_2d(prev_gray)
    curr = _to_gray_2d(curr_gray)
    if prev.shape != curr.shape:
        raise ValueError(f"Scroll estimation shape mismatch: {prev.shape} vs {curr.shape}")

    h, w = prev.shape
    if h < 8 or w < 8:
        return (0.0, 0.0, 0.0)

    hann = cv2.createHanningWindow((w, h), cv2.CV_32F)
    sobel_prev = cv2.Sobel(prev.astype(np.float32), cv2.CV_32F, 0, 1, ksize=3) * hann
    sobel_curr = cv2.Sobel(curr.astype(np.float32), cv2.CV_32F, 0, 1, ksize=3) * hann

    if float(np.max(np.abs(sobel_prev))) < 1e-5 or float(np.max(np.abs(sobel_curr))) < 1e-5:
        return (0.0, 0.0, 0.0)

    (raw_dx, raw_dy), response = cv2.phaseCorrelate(sobel_prev, sobel_curr)
    if not (math.isfinite(raw_dx) and math.isfinite(raw_dy) and math.isfinite(response)):
        return (0.0, 0.0, 0.0)

    # OpenCV phaseCorrelate(prev, curr) returns negative shift when content moves up
    # (i.e. scrolling down: curr[y] = prev[y + shift] => raw_dy = -shift).
    # Negate so dy > 0 corresponds to downward viewport scroll.
    dx = -float(raw_dx)
    dy = -float(raw_dy)
    conf = max(0.0, min(1.0, float(response)))

    # Disambiguate FFT wrap-around aliasing for shifts > H/2 (dy aliases to dy - H).
    max_shift = 0.85 * h
    if abs(dy) > 0.25 * h or conf >= 0.25:
        candidates = [cand for cand in (dy, dy + h, dy - h) if abs(cand) <= max_shift]
        if len(candidates) > 1:
            best_dy = dy
            best_ncc = _overlap_ncc(prev, curr, dx, dy)
            for cand in candidates:
                if cand == dy:
                    continue
                score = _overlap_ncc(prev, curr, dx, cand)
                if score > best_ncc:
                    best_ncc = score
                    best_dy = cand
            dy = best_dy

    return (dx, dy, conf)


class StreamKeyframeDetector:
    """O(1)-memory streaming keyframe detector supporting page flips, smooth scroll, and resume."""

    def __init__(
        self,
        *,
        roi_scan: ROIBox,
        mode: MotionMode = MotionMode.AUTO,
        config: IngestConfig | None = None,
        checkpoint: DetectorCheckpoint | None = None,
        min_emit_timestamp_sec: float = 0.0,
    ) -> None:
        self._roi_scan = roi_scan
        self._requested_mode = mode
        self._config = config or IngestConfig()
        self._min_emit_timestamp_sec = float(min_emit_timestamp_sec)

        max_window = min(
            32,
            max(
                8,
                int(
                    math.ceil(
                        max(
                            self._config.page_flip_settle_sec,
                            self._config.scroll_sharpness_window_sec,
                            1.0,
                        )
                        * self._config.scan_fps
                    )
                )
                + 4,
            ),
        )
        self._buffer: deque[_BufferedFrame] = deque(maxlen=max_window)

        self._frame_shape: tuple[int, int] | None = None
        self._crop_bounds: tuple[int, int, int, int] | None = None
        self._content_height: int = roi_scan.content_height

        self._anchor_frame: _BufferedFrame | None = None
        self._motion_ref_frame: _BufferedFrame | None = None
        self._prev_frame: _BufferedFrame | None = None
        self._pending_flip: _PendingFlip | None = None

        if checkpoint is not None:
            self._last_emitted_ts = checkpoint.last_emitted_timestamp_sec
            self._virtual_y = checkpoint.virtual_y
            self._max_covered_y = checkpoint.max_covered_y
            self._acc_dy = checkpoint.acc_dy
            self._restored_anchor_dhash = checkpoint.anchor_dhash
            self._scroll_events = checkpoint.scroll_events
            self._page_flip_events = checkpoint.page_flip_events
            self._restored_mode = checkpoint.detected_mode
            self._has_emitted_any = checkpoint.last_emitted_timestamp_sec >= 0.0
            self._last_emitted_virtual_y = checkpoint.virtual_y - checkpoint.acc_dy
        else:
            self._last_emitted_ts = -1.0
            self._virtual_y = 0.0
            self._max_covered_y = 0.0
            self._acc_dy = 0.0
            self._restored_anchor_dhash = None
            self._scroll_events = 0
            self._page_flip_events = 0
            self._restored_mode = MotionMode.AUTO
            self._has_emitted_any = False
            self._last_emitted_virtual_y = 0.0

        self._flushed = False

    def _validate_and_crop(self, frame_gray: np.ndarray) -> np.ndarray:
        img = _to_gray_2d(frame_gray)
        h, w = img.shape
        if self._frame_shape is None:
            self._frame_shape = (h, w)
            cx1 = self._roi_scan.content_x
            cy1 = self._roi_scan.content_y
            if cx1 >= w or cy1 >= h or self._roi_scan.x >= w or self._roi_scan.y >= h:
                raise ValueError(
                    f"roi_scan {self._roi_scan} lies outside frame shape {(h, w)}"
                )
            cx2 = min(w, cx1 + self._roi_scan.content_width)
            cy2 = min(h, cy1 + self._roi_scan.content_height)
            if cx2 <= cx1 or cy2 <= cy1:
                raise ValueError(
                    f"Clamped roi_scan content area is empty for frame shape {(h, w)}"
                )
            self._crop_bounds = (cx1, cy1, cx2, cy2)
            self._content_height = cy2 - cy1
        elif (h, w) != self._frame_shape:
            raise ValueError(
                f"Inconsistent frame shape: expected {self._frame_shape}, got {(h, w)}"
            )

        assert self._crop_bounds is not None
        cx1, cy1, cx2, cy2 = self._crop_bounds
        return np.ascontiguousarray(img[cy1:cy2, cx1:cx2])

    def _make_candidate(
        self,
        frame: _BufferedFrame,
        *,
        trigger_kind: FrameTriggerKind,
        scroll_dy: float,
    ) -> SelectedKeyframeCandidate:
        overlap = max(
            0.0,
            min(1.0, 1.0 - max(0.0, scroll_dy) / float(max(1, self._content_height))),
        )
        return SelectedKeyframeCandidate(
            frame_index=frame.frame_index,
            timestamp_sec=frame.timestamp_sec,
            trigger_kind=trigger_kind,
            sharpness=frame.sharpness,
            scroll_dy_from_prev=scroll_dy,
            virtual_y=frame.virtual_y,
            overlap_ratio_est=overlap,
            dhash_hex=dhash_to_hex(frame.dhash),
        )

    def _emit_frame(
        self,
        frame: _BufferedFrame,
        *,
        trigger_kind: FrameTriggerKind,
        scroll_dy: float,
    ) -> SelectedKeyframeCandidate:
        self._anchor_frame = frame
        self._motion_ref_frame = frame
        self._last_emitted_ts = frame.timestamp_sec
        self._last_emitted_virtual_y = frame.virtual_y
        self._has_emitted_any = True
        return self._make_candidate(frame, trigger_kind=trigger_kind, scroll_dy=scroll_dy)

    def _has_real_content_change(
        self,
        ref_gray: np.ndarray,
        curr_gray: np.ndarray,
        dx: float = 0.0,
        dy: float = 0.0,
    ) -> bool:
        """Check whether aligned overlap exhibits real content change beyond cursor/flicker.

        Uses both morphologically denoised diff (for cursor/clock suppression) and
        flicker-compensated un-eroded pixel diff + local 4x4 patch SSIM so thin 1px
        text strokes are never erased by 3x3 morphological opening.
        """
        overlap = _extract_aligned_overlap(ref_gray, curr_gray, dx, dy)
        if overlap is None:
            return True

        patch_a, patch_b = overlap
        diff_signed = patch_b.astype(np.int16) - patch_a.astype(np.int16)
        flicker = int(round(float(np.median(diff_signed))))
        if 0 < abs(flicker) <= 20:
            patch_b_comp = np.clip(patch_b.astype(np.int16) - flicker, 0, 255).astype(
                np.uint8
            )
            abs_diff = np.abs(diff_signed - flicker)
        else:
            patch_b_comp = patch_b
            abs_diff = np.abs(diff_signed)

        if _is_cursor_only_change(abs_diff, self._config.pixel_diff_threshold):
            return False

        denoised_ratio = compute_denoised_diff_ratio(
            patch_a,
            patch_b_comp,
            pixel_diff_threshold=self._config.pixel_diff_threshold,
            cursor_blob_max_area_ratio=self._config.cursor_blob_max_area_ratio,
        )
        if denoised_ratio >= self._config.static_area_ratio_threshold:
            return True

        raw_ratio = float(np.mean(abs_diff > self._config.pixel_diff_threshold))
        if raw_ratio >= self._config.static_area_ratio_threshold:
            return True

        h, w = patch_a.shape
        if h >= 32 and w >= 32:
            min_patch_ssim = 1.0
            max_patch_raw = 0.0
            for r in range(4):
                y0, y1 = (r * h) // 4, ((r + 1) * h) // 4
                for c in range(4):
                    x0, x1 = (c * w) // 4, ((c + 1) * w) // 4
                    tile_ssim = compute_ssim(patch_a[y0:y1, x0:x1], patch_b_comp[y0:y1, x0:x1])
                    tile_raw = float(
                        np.mean(abs_diff[y0:y1, x0:x1] > self._config.pixel_diff_threshold)
                    )
                    if tile_ssim < min_patch_ssim:
                        min_patch_ssim = tile_ssim
                    if tile_raw > max_patch_raw:
                        max_patch_raw = tile_raw
            if min_patch_ssim < 0.93 and max_patch_raw >= 0.015:
                return True

        return False

    def _is_aligned_jitter(
        self,
        ref_gray: np.ndarray,
        curr_gray: np.ndarray,
        max_shift_px: float,
    ) -> bool:
        """Return True if curr is purely a small translation (+/- flicker) of ref."""
        dx, dy, conf = estimate_vertical_scroll(ref_gray, curr_gray)
        if (
            conf < self._config.scroll_phase_confidence_min
            or abs(dx) > max_shift_px
            or abs(dy) > max_shift_px
        ):
            return False
        if _overlap_ncc(ref_gray, curr_gray, dx, dy) < 0.70:
            return False
        return not self._has_real_content_change(ref_gray, curr_gray, dx, dy)

    def _is_static_pair(self, ref: _BufferedFrame, curr: _BufferedFrame) -> bool:
        dhash_dist = hamming_distance(ref.dhash, curr.dhash)
        if dhash_dist > self._config.static_dhash_threshold:
            return False
        return not self._has_real_content_change(ref.content_gray, curr.content_gray)

    def _select_best_scroll_frame(
        self,
        curr: _BufferedFrame,
        stride_px: float,
    ) -> _BufferedFrame:
        window_sec = self._config.scroll_sharpness_window_sec
        if window_sec <= 0.0:
            return curr
        cutoff_ts = curr.timestamp_sec - window_sec
        min_virtual_y = self._last_emitted_virtual_y + 0.75 * stride_px
        candidates = [
            f
            for f in self._buffer
            if f.timestamp_sec >= cutoff_ts
            and f.timestamp_sec > self._last_emitted_ts
            and f.virtual_y >= min_virtual_y
        ]
        if not candidates:
            return curr
        return max(candidates, key=lambda f: f.sharpness)

    def _select_best_tail_frame(self, fallback: _BufferedFrame) -> _BufferedFrame:
        window_sec = max(self._config.scroll_sharpness_window_sec, 0.5)
        cutoff_ts = fallback.timestamp_sec - window_sec
        candidates = [
            f
            for f in self._buffer
            if f.timestamp_sec >= cutoff_ts
            and f.timestamp_sec > self._last_emitted_ts
            and f.timestamp_sec >= self._min_emit_timestamp_sec
            and abs(fallback.virtual_y - f.virtual_y) <= 0.25 * self._content_height
        ]
        if not candidates:
            return fallback
        return max(candidates, key=lambda f: f.sharpness)

    def process_frame(
        self,
        frame_index: int,
        timestamp_sec: float,
        frame_gray: np.ndarray,
    ) -> list[SelectedKeyframeCandidate]:
        """Consume one low-res grayscale frame in O(1) memory; frames with
        timestamp_sec < min_emit_timestamp_sec warm up anchor state without emitting
        duplicate keyframes across segment boundaries."""
        if self._flushed:
            self._flushed = False

        content_gray = self._validate_and_crop(frame_gray)
        curr = _BufferedFrame(
            frame_index=frame_index,
            timestamp_sec=float(timestamp_sec),
            content_gray=content_gray,
            dhash=compute_dhash(content_gray),
            sharpness=compute_sharpness(content_gray),
            virtual_y=self._virtual_y,
        )
        self._buffer.append(curr)

        # Warmup phase for segment overlap: restore anchor/ref without emitting or double-counting.
        if curr.timestamp_sec < self._min_emit_timestamp_sec:
            if self._anchor_frame is None:
                self._anchor_frame = curr
            elif (
                self._restored_anchor_dhash is not None
                and hamming_distance(curr.dhash, self._restored_anchor_dhash)
                <= self._config.static_dhash_threshold
            ):
                self._anchor_frame = curr
            self._motion_ref_frame = curr
            self._prev_frame = curr
            return []

        # Emit initial keyframe if no keyframe has been emitted yet in this job.
        if not self._has_emitted_any:
            self._prev_frame = curr
            return [
                self._emit_frame(
                    curr,
                    trigger_kind=FrameTriggerKind.INITIAL,
                    scroll_dy=0.0,
                )
            ]

        if self._anchor_frame is None:
            self._anchor_frame = curr
        if self._motion_ref_frame is None:
            self._motion_ref_frame = curr
        if self._prev_frame is None:
            self._prev_frame = curr

        emitted: list[SelectedKeyframeCandidate] = []

        jitter_limit = max(self._config.scroll_max_dx_px, self._config.scroll_min_dy_px)

        # Handle active page-flip settle window first.
        if self._pending_flip is not None:
            pending = self._pending_flip
            if not self._is_static_pair(self._prev_frame, curr) and not self._is_aligned_jitter(
                self._prev_frame.content_gray,
                curr.content_gray,
                jitter_limit,
            ):
                pending.last_moving_ts = curr.timestamp_sec
                pending.best_frame = curr
            elif curr.sharpness >= pending.best_frame.sharpness:
                pending.best_frame = curr

            settle_elapsed = curr.timestamp_sec - pending.last_moving_ts
            settled = settle_elapsed >= self._config.page_flip_settle_sec
            timed_out = (curr.timestamp_sec - pending.start_ts) >= max(
                self._config.page_flip_settle_sec * 3.0, 2.0
            )
            self._prev_frame = curr
            if settled or timed_out:
                best = pending.best_frame
                trigger = pending.trigger_kind
                self._pending_flip = None
                self._page_flip_events += 1
                self._acc_dy = 0.0
                emitted.append(
                    self._emit_frame(best, trigger_kind=trigger, scroll_dy=0.0)
                )
            return emitted

        # Normal steady evaluation against motion reference frame.
        if self._is_static_pair(self._motion_ref_frame, curr):
            self._prev_frame = curr
            return []

        # Guard against oscillatory handheld micro-jitter (+/- flicker) relative to anchor
        # regardless of MotionMode (including PAGE_FLIP).
        if self._is_aligned_jitter(
            self._anchor_frame.content_gray, curr.content_gray, jitter_limit
        ):
            self._prev_frame = curr
            return []

        allow_scroll = self._requested_mode != MotionMode.PAGE_FLIP
        if allow_scroll:
            dx, dy, phase_conf = estimate_vertical_scroll(
                self._motion_ref_frame.content_gray,
                curr.content_gray,
            )
            is_smooth_scroll = (
                phase_conf >= self._config.scroll_phase_confidence_min
                and abs(dx) <= self._config.scroll_max_dx_px
                and abs(dy) >= self._config.scroll_min_dy_px
            )
            if is_smooth_scroll:
                self._scroll_events += 1
                self._virtual_y += dy
                curr.virtual_y = self._virtual_y
                self._motion_ref_frame = curr
                self._prev_frame = curr

                if self._virtual_y > self._max_covered_y:
                    delta_new = self._virtual_y - self._max_covered_y
                    self._max_covered_y = self._virtual_y
                    self._acc_dy += delta_new

                stride_px = self._config.scroll_stride_ratio * self._content_height
                if self._acc_dy >= stride_px:
                    best = self._select_best_scroll_frame(curr, stride_px)
                    scroll_dy = best.virtual_y - self._last_emitted_virtual_y
                    emitted.append(
                        self._emit_frame(
                            best,
                            trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
                            scroll_dy=scroll_dy,
                        )
                    )
                    self._acc_dy = max(0.0, self._max_covered_y - best.virtual_y)
                return emitted

            # Continuous sub-threshold scroll (e.g. 1.0-2.0 px/frame): wait without
            # updating motion_ref so displacement accumulates above scroll_min_dy_px
            # rather than triggering bogus page_flip / scene_jump captures.
            if (
                phase_conf >= self._config.scroll_phase_confidence_min
                and abs(dx) <= self._config.scroll_max_dx_px
                and abs(dy) < self._config.scroll_min_dy_px
                and not (self._acc_dy > 0.0 and dy < 0.0)
                and _overlap_ncc(
                    self._motion_ref_frame.content_gray, curr.content_gray, dx, dy
                )
                >= 0.70
                and not self._has_real_content_change(
                    self._motion_ref_frame.content_gray, curr.content_gray, dx, dy
                )
            ):
                self._prev_frame = curr
                return []

        # Check page-flip, scene-jump, or localized thin-text slide update relative to anchor.
        ssim = compute_ssim(self._anchor_frame.content_gray, curr.content_gray)
        ssim_diff = 1.0 - ssim
        has_content_update = ssim_diff >= self._config.page_flip_ssim_diff_min or (
            not self._is_static_pair(self._anchor_frame, curr)
            and self._has_real_content_change(self._anchor_frame.content_gray, curr.content_gray)
        )
        if has_content_update:
            trigger = (
                FrameTriggerKind.SCENE_JUMP
                if (
                    self._requested_mode == MotionMode.SCROLL
                    or (self.detected_mode == MotionMode.SCROLL and self._scroll_events >= 3)
                )
                else FrameTriggerKind.PAGE_FLIP
            )
            if self._config.page_flip_settle_sec <= 0.0:
                self._page_flip_events += 1
                self._acc_dy = 0.0
                self._prev_frame = curr
                emitted.append(self._emit_frame(curr, trigger_kind=trigger, scroll_dy=0.0))
                return emitted

            self._pending_flip = _PendingFlip(
                start_ts=curr.timestamp_sec,
                last_moving_ts=curr.timestamp_sec,
                best_frame=curr,
                trigger_kind=trigger,
            )
            self._prev_frame = curr
            return []

        self._prev_frame = curr
        return []

    def flush(self) -> list[SelectedKeyframeCandidate]:
        """Finalize stream at true video EOF ONLY (never at intermediate segments)
        and emit trailing unseen page/scroll frame if needed."""
        if self._flushed or self._prev_frame is None:
            return []
        self._flushed = True

        if self._pending_flip is not None:
            pending = self._pending_flip
            self._pending_flip = None
            best = pending.best_frame
            if best.timestamp_sec > self._last_emitted_ts and (
                best.timestamp_sec >= self._min_emit_timestamp_sec
            ):
                self._page_flip_events += 1
                self._acc_dy = 0.0
                return [
                    self._emit_frame(
                        best,
                        trigger_kind=pending.trigger_kind,
                        scroll_dy=0.0,
                    )
                ]
            return []

        if self._anchor_frame is None or self._prev_frame.timestamp_sec <= self._last_emitted_ts:
            return []
        if self._prev_frame.timestamp_sec < self._min_emit_timestamp_sec:
            return []

        tail_candidate = self._select_best_tail_frame(self._prev_frame)
        has_unseen_scroll = self._acc_dy >= max(
            self._config.scroll_min_dy_px * 2.0,
            0.10 * self._content_height,
        )
        has_unseen_content = False
        if not has_unseen_scroll:
            jitter_limit = max(self._config.scroll_max_dx_px, self._config.scroll_min_dy_px)
            if not self._is_static_pair(
                self._anchor_frame, tail_candidate
            ) and not self._is_aligned_jitter(
                self._anchor_frame.content_gray, tail_candidate.content_gray, jitter_limit
            ):
                ssim_diff = 1.0 - compute_ssim(
                    self._anchor_frame.content_gray, tail_candidate.content_gray
                )
                has_unseen_content = ssim_diff >= 0.03 or self._has_real_content_change(
                    self._anchor_frame.content_gray, tail_candidate.content_gray
                )

        if not (has_unseen_scroll or has_unseen_content):
            return []

        scroll_dy = (
            tail_candidate.virtual_y - self._last_emitted_virtual_y
            if has_unseen_scroll
            else 0.0
        )
        self._acc_dy = 0.0
        return [
            self._emit_frame(
                tail_candidate,
                trigger_kind=FrameTriggerKind.FINAL,
                scroll_dy=scroll_dy,
            )
        ]

    def export_checkpoint(self, *, segment_index: int = 0) -> DetectorCheckpoint:
        """Snapshot JSON-serializable state for SQLite segment checkpointing."""
        anchor_dhash = (
            self._anchor_frame.dhash
            if self._anchor_frame is not None
            else self._restored_anchor_dhash
        )
        return DetectorCheckpoint(
            last_emitted_timestamp_sec=self._last_emitted_ts,
            virtual_y=self._virtual_y,
            max_covered_y=self._max_covered_y,
            acc_dy=self._acc_dy,
            anchor_dhash=anchor_dhash,
            scroll_events=self._scroll_events,
            page_flip_events=self._page_flip_events,
            detected_mode=self.detected_mode,
            segment_index=segment_index,
        )

    @property
    def detected_mode(self) -> MotionMode:
        """Dominant recording mode observed so far (PAGE_FLIP / SCROLL / AUTO)."""
        if self._requested_mode != MotionMode.AUTO:
            return self._requested_mode
        if self._scroll_events == 0 and self._page_flip_events == 0:
            return self._restored_mode
        if self._scroll_events > self._page_flip_events:
            return MotionMode.SCROLL
        return MotionMode.PAGE_FLIP
