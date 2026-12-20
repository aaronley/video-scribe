"""Pure OpenCV/NumPy detector for screen-recording UI chrome & identity regions.

Identifies top browser tab/address bars, bottom OS taskbar/clock strips,
floating notification banners, and corner avatar/username pills while staying
conservative (zero false positives) on clean full-bleed document scans.
Zero network imports.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

from video_scribe.privacy.detectors.protocol import DetectorCapability
from video_scribe.privacy.detectors.qr_detector import _to_rgb_array
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    DetectionEvidence,
    MarkCategory,
    ObservationStatus,
    PrivacyFinding,
    SourceRef,
    SupportStatus,
)

__all__ = ["UiChromeIdentityDetector", "detect_white_page_horizontal_bounds"]

_DETECTOR_ID = "privacy.visual.ui_chrome"
_DETECTOR_VERSION = "1.0.0"

_CHROME_OCR_RE = re.compile(
    r"(?i)(?:https?://|localhost\b|\b\d{1,2}:\d{2}(?:\s*[AP]M)?\b|"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|"
    r"\b[a-z0-9-]+\.(?:com|io|org|net|internal|corp|local)\b)"
)


def _digest_tag(
    source: SourceRef,
    artifact_sha256: str,
    detector_id: str,
    index: int,
    detail: str,
) -> str:
    raw = (
        f"{source.job_id}|{source.source_id}|{source.frame_id or ''}|"
        f"{artifact_sha256}|{detector_id}|{index}|{detail}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _iou(a: NormBBox, b: NormBBox) -> float:
    ix1 = max(a.x1, b.x1)
    iy1 = max(a.y1, b.y1)
    ix2 = min(a.x2, b.x2)
    iy2 = min(a.y2, b.y2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = (a.x2 - a.x1) * (a.y2 - a.y1)
    area_b = (b.x2 - b.x1) * (b.y2 - b.y1)
    union = area_a + area_b - inter
    return inter / union if union > 1e-12 else 0.0


def _detect_horizontal_chrome_bars(
    rgb: npt.NDArray[np.uint8],
    gray: npt.NDArray[np.float32],
    body_med_rgb: npt.NDArray[np.float32],
) -> list[tuple[NormBBox, float, str]]:
    """Detect flush top browser chrome bars and bottom OS taskbar strips."""
    h, w = rgb.shape[:2]
    if h < 64 or w < 64:
        return []

    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    row_edge_frac = np.mean(gy >= 20.0, axis=1)
    rgb_f = rgb.astype(np.float32)
    diff_body = np.max(np.abs(rgb_f - body_med_rgb.reshape(1, 1, 3)), axis=2)

    hits: list[tuple[NormBBox, float, str]] = []
    min_bar_h = max(14, int(0.025 * h))
    max_bar_h = max(min_bar_h + 2, int(0.16 * h))

    # 1. Top browser tab/address bar (flush to y=0)
    top_edge_delta = float(np.median(diff_body[: min(8, min_bar_h), :]))
    if top_edge_delta >= 10.0:
        for row in range(max_bar_h, min_bar_h - 1, -1):
            win = row_edge_frac[max(0, row - 1) : min(h, row + 2)]
            if float(np.max(win)) < 0.62:
                continue
            strip_delta = float(np.median(diff_body[:row, :]))
            if strip_delta >= 10.0:
                bbox = NormBBox.from_raw(0.0, 0.0, 1.0, row / float(h), min_span=1e-4)
                if bbox is not None:
                    conf = min(0.96, 0.78 + min(0.18, strip_delta / 120.0))
                    hits.append((bbox, conf, "top_browser_bar"))
                break

    # 2. Bottom OS taskbar / clock strip (flush to y=h)
    bot_edge_delta = float(np.median(diff_body[max(0, h - min(8, min_bar_h)) :, :]))
    if bot_edge_delta >= 10.0:
        start_row = max(h - max_bar_h, 0)
        end_row = min(h - min_bar_h, h - 1)
        for row in range(start_row, end_row + 1):
            win = row_edge_frac[max(0, row - 1) : min(h, row + 2)]
            if float(np.max(win)) < 0.62:
                continue
            strip_delta = float(np.median(diff_body[row:, :]))
            if strip_delta >= 10.0:
                bbox = NormBBox.from_raw(0.0, row / float(h), 1.0, 1.0, min_span=1e-4)
                if bbox is not None:
                    conf = min(0.96, 0.78 + min(0.18, strip_delta / 120.0))
                    hits.append((bbox, conf, "bottom_taskbar"))
                break

    return hits


def _detect_corner_pills_and_banners(
    rgb: npt.NDArray[np.uint8],
    body_med_rgb: npt.NDArray[np.float32],
    bar_boxes: Sequence[NormBBox],
) -> list[tuple[NormBBox, MarkCategory, float, str]]:
    """Detect corner avatar badges, username pills, and notification banners."""
    h, w = rgb.shape[:2]
    if h < 64 or w < 64:
        return []

    rgb_f = rgb.astype(np.float32)
    diff_body = np.max(np.abs(rgb_f - body_med_rgb.reshape(1, 1, 3)), axis=2)
    c_max = np.max(rgb, axis=2)
    c_min = np.min(rgb, axis=2)
    chroma = (c_max - c_min).astype(np.float32)

    fg_mask = (diff_body >= 18.0).astype(np.uint8) * 255
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    closed = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel)
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)

    img_area = float(w * h)
    hits: list[tuple[NormBBox, MarkCategory, float, str]] = []
    for idx in range(1, num_labels):
        cx = int(stats[idx, cv2.CC_STAT_LEFT])
        cy = int(stats[idx, cv2.CC_STAT_TOP])
        cw = int(stats[idx, cv2.CC_STAT_WIDTH])
        ch = int(stats[idx, cv2.CC_STAT_HEIGHT])
        area = int(stats[idx, cv2.CC_STAT_AREA])
        if cw < 18 or ch < 16:
            continue
        area_frac = float(cw * ch) / img_area
        if not (0.001 <= area_frac <= 0.12):
            continue
        aspect = float(cw) / float(max(1, ch))
        if not (0.65 <= aspect <= 8.5):
            continue
        fill_ratio = float(area) / float(cw * ch)
        if fill_ratio < 0.45:
            continue

        bbox = NormBBox.from_raw(
            cx / float(w),
            cy / float(h),
            (cx + cw) / float(w),
            (cy + ch) / float(h),
            min_span=1e-4,
        )
        if bbox is None:
            continue
        in_edge_y = bbox.y2 <= 0.24 or bbox.y1 >= 0.76
        in_corner_or_wide = bbox.x1 >= 0.60 or bbox.x2 <= 0.40 or (cw / float(w)) >= 0.22
        if not (in_edge_y and in_corner_or_wide):
            continue
        if any(_iou(bbox, bar) >= 0.30 for bar in bar_boxes):
            continue
        # Skip components completely enclosed in an already-detected full-width bar.
        if any(
            bbox.x1 >= bar.x1 and bbox.x2 <= bar.x2 and bbox.y1 >= bar.y1 and bbox.y2 <= bar.y2
            for bar in bar_boxes
        ):
            continue

        patch_chroma = chroma[cy : cy + ch, cx : cx + cw]
        patch_diff = diff_body[cy : cy + ch, cx : cx + cw]
        chroma_frac = float(np.mean(patch_chroma >= 18.0))
        med_diff = float(np.median(patch_diff))
        if chroma_frac < 0.30 and (fill_ratio < 0.68 or med_diff < 22.0 or ch < 20):
            continue

        is_avatar = aspect <= 1.45 and area_frac <= 0.025
        category = MarkCategory.VIS_LOGO if is_avatar else MarkCategory.VIS_TEXT
        detail = "corner_avatar_badge" if is_avatar else "notification_or_user_pill"
        conf = min(0.92, 0.72 + 0.15 * max(chroma_frac, min(1.0, med_diff / 100.0)))
        hits.append((bbox, category, conf, detail))

    return hits


class UiChromeIdentityDetector:
    """Detect browser/OS UI chrome and corner identity pills (``family='visual'``)."""

    def __init__(self) -> None:
        self._capability = DetectorCapability(
            detector_id=_DETECTOR_ID,
            detector_version=_DETECTOR_VERSION,
            family="visual",
            supported_modalities=("image", "ui_chrome"),
            offline_capable=True,
            default_enabled=True,
            support_status=SupportStatus.SUPPORTED,
        )

    @property
    def capability(self) -> DetectorCapability:
        return self._capability

    def is_available(self) -> bool:
        return True

    def health_check(self) -> tuple[SupportStatus, str]:
        return SupportStatus.SUPPORTED, "OpenCV/NumPy UI chrome detector ready"

    def detect_frame(
        self,
        rgb_or_bgr_image: Image.Image | npt.NDArray[np.uint8],
        *,
        frame_id: str,
        artifact_sha256: str,
        policy_fingerprint: str,
        source_ref: SourceRef | None = None,
        job_id: str = "privacy_ui_chrome",
        source_id: str | None = None,
        is_bgr: bool = False,
        ocr_boxes: Sequence[OcrTextBox] = (),
    ) -> tuple[tuple[PrivacyFinding, ...], tuple[DetectionEvidence, ...]]:
        """Detect UI chrome bars, notification banners, and corner identity badges."""
        src = source_ref or SourceRef(
            job_id=job_id,
            source_id=source_id or frame_id,
            frame_id=frame_id,
        )
        rgb = _to_rgb_array(rgb_or_bgr_image, is_bgr=is_bgr)
        h, w = rgb.shape[:2]
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)

        y1_b, y2_b = max(0, int(0.20 * h)), min(h, max(1, int(0.80 * h)))
        x1_b, x2_b = max(0, int(0.10 * w)), min(w, max(1, int(0.90 * w)))
        body_patch = rgb[y1_b:y2_b, x1_b:x2_b].reshape(-1, 3)
        body_med_rgb = np.median(body_patch, axis=0).astype(np.float32)

        raw_hits: list[tuple[NormBBox, MarkCategory, str, float, str]] = []
        bar_hits = _detect_horizontal_chrome_bars(rgb, gray, body_med_rgb)
        bar_boxes: list[NormBBox] = []
        for bbox, conf, detail in bar_hits:
            bar_boxes.append(bbox)
            raw_hits.append((bbox, MarkCategory.VIS_TEXT, f"{_DETECTOR_ID}.bar", conf, detail))

        for bbox, category, conf, detail in _detect_corner_pills_and_banners(
            rgb, body_med_rgb, bar_boxes
        ):
            sub_id = (
                f"{_DETECTOR_ID}.avatar_badge"
                if category == MarkCategory.VIS_LOGO
                else f"{_DETECTOR_ID}.banner"
            )
            raw_hits.append((bbox, category, sub_id, conf, detail))

        for obox in ocr_boxes:
            if not obox.text or not (obox.bbox_norm.y2 <= 0.16 or obox.bbox_norm.y1 >= 0.84):
                continue
            if _CHROME_OCR_RE.search(obox.text) is None:
                continue
            if any(_iou(obox.bbox_norm, existing[0]) >= 0.25 for existing in raw_hits):
                continue
            if any(
                obox.bbox_norm.y1 >= bar.y1 and obox.bbox_norm.y2 <= bar.y2
                for bar in bar_boxes
            ):
                continue
            raw_hits.append(
                (
                    obox.bbox_norm,
                    MarkCategory.VIS_TEXT,
                    f"{_DETECTOR_ID}.ocr_chrome",
                    0.88,
                    "ocr_edge_chrome",
                )
            )

        return _build_ui_outputs(
            raw_hits,
            source=src,
            artifact_sha256=artifact_sha256,
            policy_fingerprint=policy_fingerprint,
        )


def _build_ui_outputs(
    raw_hits: Sequence[tuple[NormBBox, MarkCategory, str, float, str]],
    *,
    source: SourceRef,
    artifact_sha256: str,
    policy_fingerprint: str,
) -> tuple[tuple[PrivacyFinding, ...], tuple[DetectionEvidence, ...]]:
    findings: list[PrivacyFinding] = []
    evidences: list[DetectionEvidence] = []
    for idx, (bbox, category, det_id, conf, detail) in enumerate(raw_hits):
        tag = _digest_tag(source, artifact_sha256, det_id, idx, detail)
        ev_id = f"ev_ui_{tag[:16]}"
        evidences.append(
            DetectionEvidence(
                evidence_id=ev_id,
                source_ref=source,
                artifact_sha256=artifact_sha256,
                detector_id=det_id,
                detector_version=_DETECTOR_VERSION,
                policy_fingerprint=policy_fingerprint,
                mark_category=category,
                support_status=SupportStatus.SUPPORTED,
                observation=ObservationStatus.DETECTED,
                confidence=conf,
                coordinate_space="frame_norm",
                bbox=bbox,
            )
        )
        findings.append(
            PrivacyFinding(
                finding_id=f"ui_{tag[16:28]}_{idx:03d}",
                source=source,
                category=category,
                confidence=conf,
                detector_id=det_id,
                detector_version=_DETECTOR_VERSION,
                bbox_norm=bbox,
                evidence_ref_id=f"ref_ui_{tag[28:44]}",
                evidence_id=ev_id,
            )
        )

    if not evidences:
        tag = _digest_tag(source, artifact_sha256, _DETECTOR_ID, 0, "not_detected")
        evidences.append(
            DetectionEvidence(
                evidence_id=f"ev_ui_{tag[:16]}",
                source_ref=source,
                artifact_sha256=artifact_sha256,
                detector_id=_DETECTOR_ID,
                detector_version=_DETECTOR_VERSION,
                policy_fingerprint=policy_fingerprint,
                mark_category=MarkCategory.VIS_TEXT,
                support_status=SupportStatus.SUPPORTED,
                observation=ObservationStatus.NOT_DETECTED,
                confidence=0.95,
                coordinate_space="frame_norm",
            )
        )
    return tuple(findings), tuple(evidences)


def detect_white_page_horizontal_bounds(
    rgb_or_bgr_image: Image.Image | npt.NDArray[np.uint8],
    *,
    y_top: int = 0,
    y_bottom: int | None = None,
    min_white_p75: float = 244.0,
    min_page_width_ratio: float = 0.35,
    inner_trim_px: int = 4,
    is_bgr: bool = False,
) -> tuple[int, int] | None:
    """Locate the white document page ``(x_left, x_right)`` excluding gray outer viewer margins.

    Returns ``None`` when the image is already full-bleed white (no distinct outer
    gray margins) or when no reliable white-page span covers at least
    ``min_page_width_ratio`` of the frame width.
    """
    rgb = _to_rgb_array(rgb_or_bgr_image, is_bgr=is_bgr)
    h, w = rgb.shape[:2]
    if h < 32 or w < 64:
        return None
    top = max(0, min(h - 1, int(y_top)))
    bottom = h if y_bottom is None else max(top + 1, min(h, int(y_bottom)))
    gray = cv2.cvtColor(rgb[top:bottom, :], cv2.COLOR_RGB2GRAY)
    col_p75 = np.percentile(gray, 75, axis=0)
    white_cols = np.where(col_p75 >= float(min_white_p75))[0]
    if len(white_cols) < int(w * float(min_page_width_ratio)):
        return None
    xl = int(white_cols[0])
    xr = int(white_cols[-1]) + 1
    if xl <= 2 and xr >= w - 2:
        return None
    trim = max(0, int(inner_trim_px))
    xl = min(xr - 10, xl + trim)
    xr = max(xl + 10, xr - trim)
    if xr - xl < int(w * float(min_page_width_ratio)):
        return None
    return xl, xr
