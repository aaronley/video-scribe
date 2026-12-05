"""Local CV/Pillow visual privacy detectors and Z1 figure-crop inspection.

Zero external dependencies beyond Pillow, OpenCV (``cv2``), NumPy, and the
Python standard library. Never performs network calls or imports HTTP/socket
clients.
"""

from __future__ import annotations

import hashlib
import io
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

from video_scribe.cancellation import CancelToken
from video_scribe.config import validate_local_template_path
from video_scribe.privacy.detectors.qr_detector import QrBarcodeDetector
from video_scribe.privacy.detectors.ui_chrome_detector import UiChromeIdentityDetector
from video_scribe.privacy.metadata import inspect_image_metadata, verify_image_metadata_clean
from video_scribe.privacy.models import (
    DynamicFrameCheckResult,
    FigureCropInspectionResult,
    OverlapAssessment,
    VisualDetectionConfig,
    VisualInspectionReport,
)
from video_scribe.privacy.sanitizer import (
    LocalOcrProvider,
    OcrTextBox,
    transform_bbox_step,
)
from video_scribe.privacy.semantic_detector import (
    CustomPrivacyDictionary,
    detect_text_findings,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    CoordinateTransformStep,
    DetectionEvidence,
    MarkCategory,
    ObservationStatus,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
    SupportStatus,
)

__all__ = [
    "LayeredVisualInspectionReport",
    "assess_content_overlap",
    "detect_logo_candidates",
    "detect_repeated_visual_marks",
    "inspect_cropped_figure_z1",
    "inspect_frame_visual",
    "inspect_frame_visual_layered",
    "verify_dynamic_frame_identities",
]

_DETECTOR_VERSION = "1.0.0"

_MULTILINGUAL_PROTECTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bTOP\s+SECRET\b", re.IGNORECASE),
    re.compile(r"\bINTERNAL\s+ONLY\b", re.IGNORECASE),
    re.compile(r"\bDO\s+NOT\s+DISTRIBUTE\b", re.IGNORECASE),
    re.compile(r"\bALL\s+RIGHTS\s+RESERVED\b", re.IGNORECASE),
    re.compile(r"\bCONFIDENTIAL\b", re.IGNORECASE),
    re.compile(r"\bRESTRICTED\b", re.IGNORECASE),
    re.compile(r"\bPROPRIETARY\b", re.IGNORECASE),
    re.compile(r"\bCOPYRIGHT\b", re.IGNORECASE),
    re.compile(r"\bCLASSIFIED\b", re.IGNORECASE),
    re.compile(r"\bDRM\b", re.IGNORECASE),
    re.compile(r"©"),
    # Chinese (Simplified & Traditional)
    re.compile(
        r"内部机密|內部機密|受版权保护|受版權保護|版权所有|版權所有"
        r"|严禁外传|嚴禁外傳|禁止外发|禁止外發|仅供内部|僅供內部|绝密|絕密|机密|機密|秘密"
    ),
    # Japanese
    re.compile(r"社外秘|極秘|複製禁止|無断転載禁止|社外持ち出し禁止"),
    # Korean
    re.compile(r"대외비|기밀|극비|비밀|무단복제금지|사외비"),
    # German
    re.compile(
        r"\b(?:VERTRAULICH|STRENG\s+GEHEIM|GEHEIM|URHEBERRECHT|"
        r"NUR\s+FÜR\s+DEN\s+INTERNEN\s+GEBRAUCH)\b",
        re.IGNORECASE,
    ),
    # French
    re.compile(
        r"\b(?:CONFIDENTIEL|TRÈS\s+SECRET|DIFFUSION\s+RESTREINTE|"
        r"USAGE\s+INTERNE|DROIT\s+D'AUTEUR)\b",
        re.IGNORECASE,
    ),
    # Spanish
    re.compile(
        r"\b(?:CONFIDENCIAL|ALTO\s+SECRETO|USO\s+INTERNO|"
        r"PROHIBIDA\s+SU\s+DISTRIBUCIÓN|DERECHOS\s+DE\s+AUTOR)\b",
        re.IGNORECASE,
    ),
)

_SPACED_SINGLE_CHAR_RE = re.compile(r"(?<!\w)(?:[A-Za-z]\s+){3,}[A-Za-z](?!\w)")
_SPACED_CJK_CHAR_RE = re.compile(
    r"(?:[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]\s+){1,}"
    r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]"
)


def _check_cancel(cancel_token: CancelToken | None) -> None:
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()


def _make_visual_finding(
    *,
    index: int,
    source: SourceRef,
    category: MarkCategory,
    detector_id: str,
    confidence: float,
    bbox_norm: NormBBox | None = None,
    policy_reason: ReasonCode | None = None,
    detail_key: str = "",
) -> PrivacyFinding:
    bbox_tag = (
        f"{bbox_norm.x1:.4f},{bbox_norm.y1:.4f},{bbox_norm.x2:.4f},{bbox_norm.y2:.4f}"
        if bbox_norm is not None
        else "nobox"
    )
    raw = (
        f"{source.job_id}|{source.source_id}|{source.frame_id or ''}|"
        f"{index}|{detector_id}|{category.value}|{bbox_tag}|{detail_key}"
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return PrivacyFinding(
        finding_id=f"vis_{digest[:12]}_{index:03d}",
        source=source,
        category=category,
        confidence=max(0.0, min(1.0, float(confidence))),
        detector_id=detector_id,
        detector_version=_DETECTOR_VERSION,
        bbox_norm=bbox_norm,
        policy_reason=policy_reason,
        evidence_ref_id=f"ev_vis_{digest[12:28]}",
    )


def _pil_to_rgb_array(image: Image.Image) -> npt.NDArray[np.uint8]:
    """Convert a Pillow Image to an RGB uint8 NumPy array without mutating the input."""
    if image.mode == "RGB":
        return np.asarray(image, dtype=np.uint8)
    if image.mode in {"RGBA", "LA", "PA"} or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        rgba.close()
        arr = np.asarray(bg, dtype=np.uint8).copy()
        bg.close()
        return arr
    converted = image.convert("RGB")
    arr = np.asarray(converted, dtype=np.uint8).copy()
    converted.close()
    return arr


def _resize_working(
    rgb: npt.NDArray[np.uint8],
    max_side: int = 960,
) -> tuple[npt.NDArray[np.uint8], float]:
    h, w = rgb.shape[:2]
    longest = max(h, w)
    if longest <= max_side or longest <= 0:
        return rgb, 1.0
    scale = float(max_side) / float(longest)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    resized = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(resized, dtype=np.uint8), scale


def _estimate_background_rgb_and_gray(
    rgb: npt.NDArray[np.uint8],
) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.float32]]:
    """Estimate smooth local paper/screen background using fast coarse median filtering."""
    h, w = rgb.shape[:2]
    if min(h, w) < 32:
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
        med_rgb = np.median(rgb.reshape(-1, 3), axis=0).astype(np.float32)
        bg_rgb = np.broadcast_to(med_rgb, (h, w, 3)).astype(np.float32)
        med_gray = float(np.median(gray))
        bg_gray = np.full((h, w), med_gray, dtype=np.float32)
        return bg_rgb, bg_gray

    small_rgb = np.ascontiguousarray(rgb[::8, ::8])
    sw = small_rgb.shape[1]
    sh = small_rgb.shape[0]
    ksize = min(15, (min(sw, sh) // 2) * 2 - 1)
    ksize = max(3, ksize | 1)
    med_small = cv2.medianBlur(small_rgb, ksize)
    bg_rgb_u8 = cv2.resize(med_small, (w, h), interpolation=cv2.INTER_LINEAR)
    bg_gray = cv2.cvtColor(bg_rgb_u8, cv2.COLOR_RGB2GRAY).astype(np.float32)
    return bg_rgb_u8.astype(np.float32), bg_gray


def _bbox_iou(a: NormBBox, b: NormBBox) -> float:
    ix1 = max(a.x1, b.x1)
    iy1 = max(a.y1, b.y1)
    ix2 = min(a.x2, b.x2)
    iy2 = min(a.y2, b.y2)
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, (a.x2 - a.x1) * (a.y2 - a.y1))
    area_b = max(0.0, (b.x2 - b.x1) * (b.y2 - b.y1))
    union = area_a + area_b - inter
    return inter / union if union > 1e-12 else 0.0


def _bbox_overlap_min_frac(a: NormBBox, b: NormBBox) -> float:
    ix1 = max(a.x1, b.x1)
    iy1 = max(a.y1, b.y1)
    ix2 = min(a.x2, b.x2)
    iy2 = min(a.y2, b.y2)
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(1e-12, (a.x2 - a.x1) * (a.y2 - a.y1))
    area_b = max(1e-12, (b.x2 - b.x1) * (b.y2 - b.y1))
    return inter / min(area_a, area_b)


def _nms_detections(
    candidates: Sequence[tuple[float, NormBBox]],
    *,
    iou_threshold: float = 0.30,
) -> list[tuple[float, NormBBox]]:
    ordered = sorted(
        candidates,
        key=lambda item: (-item[0], item[1].y1, item[1].x1, item[1].y2, item[1].x2),
    )
    kept: list[tuple[float, NormBBox]] = []
    for score, box in ordered:
        if any(_bbox_iou(box, prev_box) >= iou_threshold for _, prev_box in kept):
            continue
        kept.append((score, box))
    return kept


def _normalize_text_compact(text: str) -> str:
    stripped = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    nfkc = unicodedata.normalize("NFKC", stripped)
    collapsed = _SPACED_SINGLE_CHAR_RE.sub(lambda m: m.group(0).replace(" ", ""), nfkc)
    collapsed = _SPACED_CJK_CHAR_RE.sub(lambda m: m.group(0).replace(" ", ""), collapsed)
    return collapsed


def _is_protected_ocr_text(text: str, source: SourceRef) -> bool:
    if not text or not text.strip():
        return False
    findings = detect_text_findings(text, source=source)
    if any(f.category == MarkCategory.PROTECTED for f in findings):
        return True
    compact = _normalize_text_compact(text)
    if compact != text:
        findings_compact = detect_text_findings(compact, source=source)
        if any(f.category == MarkCategory.PROTECTED for f in findings_compact):
            return True
    for pat in _MULTILINGUAL_PROTECTED_PATTERNS:
        if pat.search(text) is not None or pat.search(compact) is not None:
            return True
    return False


def _match_seed_locations(
    subtle: npt.NDArray[np.float32],
    seed_box: tuple[int, int, int, int],
    *,
    match_threshold: float = 0.68,
) -> list[tuple[float, NormBBox]]:
    h, w = subtle.shape[:2]
    sx, sy, sw, sh = seed_box
    tmpl = subtle[sy : sy + sh, sx : sx + sw]
    if tmpl.size == 0 or float(np.std(tmpl)) < 2.5:
        return []
    if sw >= w or sh >= h:
        return []

    res = cv2.matchTemplate(subtle, tmpl, cv2.TM_CCOEFF_NORMED)
    ys, xs = np.where(res >= match_threshold)
    if len(xs) == 0:
        return []

    scores = res[ys, xs]
    order = np.argsort(-scores)
    raw_candidates: list[tuple[float, NormBBox]] = []
    # Cap candidate peaks before NMS to keep worst-case CPU bounded
    for idx in order[:256]:
        px = int(xs[idx])
        py = int(ys[idx])
        score = float(scores[idx])
        if not math.isfinite(score):
            continue
        patch = subtle[py : py + sh, px : px + sw]
        if float(np.std(patch)) < 2.0:
            continue
        box = NormBBox.from_raw(
            px / float(w),
            py / float(h),
            (px + sw) / float(w),
            (py + sh) / float(h),
            min_span=1e-4,
        )
        if box is not None:
            raw_candidates.append((min(0.99, max(0.0, score)), box))

    return _nms_detections(raw_candidates, iou_threshold=0.25)


def _detect_periodic_lattice_fallback(
    subtle: npt.NDArray[np.float32],
    *,
    min_repeat_tiles: int,
) -> list[tuple[float, NormBBox]]:
    """Fallback FFT off-axis periodicity check when tiled marks coalesce into few blobs."""
    h, w = subtle.shape[:2]
    if min(h, w) < 64:
        return []
    nz_frac = float(np.count_nonzero(subtle >= 8.0)) / float(h * w)
    if nz_frac < 0.015:
        return []

    small_w, small_h = 256, 256
    small = cv2.resize(subtle, (small_w, small_h), interpolation=cv2.INTER_AREA)
    centered = small - float(np.mean(small))
    energy = float(np.sum(centered * centered))
    if energy <= 1e-3:
        return []

    spectrum = np.fft.rfft2(centered)
    autocorr = np.fft.irfft2(spectrum * np.conj(spectrum), s=(small_h, small_w))
    autocorr /= energy
    shifted = np.fft.fftshift(autocorr)

    cy, cx = small_h // 2, small_w // 2
    yy, xx = np.ogrid[:small_h, :small_w]
    dx = np.abs(xx - cx)
    dy = np.abs(yy - cy)
    # Strictly off-axis 2D lattice peaks (must exceed both axis-aligned ridges to reject tables)
    off_axis = (dx >= 12) & (dy >= 12) & (dx <= small_w // 3) & (dy <= small_h // 3)
    vert_ridge = np.maximum(0.0, shifted[:, cx : cx + 1])
    horiz_ridge = np.maximum(0.0, shifted[cy : cy + 1, :])
    isolated_2d = shifted > 1.35 * np.maximum(vert_ridge, horiz_ridge)
    masked = np.where(off_axis & isolated_2d, shifted, 0.0)
    peak_val = float(np.max(masked))
    if peak_val < 0.35:
        return []

    # Locate the strongest repeated blocks along a coarse grid
    grid_rows, grid_cols = 4, 4
    cell_h, cell_w = h // grid_rows, w // grid_cols
    hits: list[tuple[float, NormBBox]] = []
    for r in range(grid_rows):
        for c in range(grid_cols):
            y1, y2 = r * cell_h, min(h, (r + 1) * cell_h)
            x1, x2 = c * cell_w, min(w, (c + 1) * cell_w)
            cell = subtle[y1:y2, x1:x2]
            nz_cell = float(np.count_nonzero(cell >= 8.0)) / float(cell.size)
            if float(np.std(cell)) >= 3.0 and nz_cell >= 0.03:
                box = NormBBox.from_raw(x1 / w, y1 / h, x2 / w, y2 / h, min_span=1e-4)
                if box is not None:
                    hits.append((min(0.88, 0.55 + peak_val), box))
    return hits if len(hits) >= min_repeat_tiles else []


def _compute_subtle_watermark_map(
    rgb_full: npt.NDArray[np.uint8],
) -> tuple[npt.NDArray[np.float32], int, int]:
    """Compute working-resolution watermark signal map excluding foreground ink."""
    rgb, scale = _resize_working(rgb_full, max_side=640)
    h, w = rgb.shape[:2]
    if min(h, w) < 24:
        return np.zeros((0, 0), dtype=np.float32), h, w

    bg_rgb, bg_gray = _estimate_background_rgb_and_gray(rgb)
    bg_med = float(np.median(bg_gray))
    is_light_theme = bg_med >= 115.0
    ref_span = bg_med if is_light_theme else (255.0 - bg_med)

    if scale < 1.0:
        # Compute dark-ink mask at 0.5x stride (4x fewer pixels than 1080p) only
        # when the strided grid still exceeds the 640px working resolution.
        stride = 2 if max(rgb_full.shape[:2]) >= 1400 else 1
        rgb_s = rgb_full[::stride, ::stride]
        bg_gray_s = cv2.resize(
            bg_gray,
            (rgb_s.shape[1], rgb_s.shape[0]),
            interpolation=cv2.INTER_LINEAR,
        )
    else:
        rgb_s = rgb
        bg_gray_s = bg_gray

    gray_s = cv2.cvtColor(rgb_s, cv2.COLOR_RGB2GRAY).astype(np.float32)
    ink_diff = (
        np.maximum(0.0, bg_gray_s - gray_s)
        if is_light_theme
        else np.maximum(0.0, gray_s - bg_gray_s)
    )
    ch_max = np.maximum(np.maximum(rgb_s[:, :, 0], rgb_s[:, :, 1]), rgb_s[:, :, 2])
    ch_min = np.minimum(np.minimum(rgb_s[:, :, 0], rgb_s[:, :, 1]), rgb_s[:, :, 2])
    neutral = (ch_max - ch_min) < 28
    strong_mask = (ink_diff >= 40.0) & neutral
    strong_frac = float(np.count_nonzero(strong_mask)) / float(ink_diff.size)
    if strong_frac >= 0.0015:
        ink_peak = float(np.percentile(ink_diff[strong_mask], 95))
    else:
        ink_peak = 0.0
    if strong_frac >= 0.0015 and ink_peak >= 98.0:
        ink_thresh = min(115.0, max(0.38 * ref_span, 0.58 * ink_peak))
    else:
        ink_thresh = 115.0

    # On light-theme screen photos, dark black strokes with LCD subpixel fringing
    # stay dark across all three RGB channels (ch_max < 90).
    all_dark_ink = is_light_theme and (ch_max < 90)
    ink_bool = (ink_diff > ink_thresh) & (neutral | all_dark_ink)
    if scale < 1.0:
        ink_down = cv2.resize(ink_bool.astype(np.uint8) * 255, (w, h), interpolation=cv2.INTER_AREA)
        ink_mask = (ink_down > 2).astype(np.uint8)
    else:
        ink_mask = ink_bool.astype(np.uint8)

    diff_f = np.abs(rgb.astype(np.float32) - bg_rgb)
    diff_rgb = np.maximum(np.maximum(diff_f[:, :, 0], diff_f[:, :, 1]), diff_f[:, :, 2])
    ink_dilated = cv2.dilate(ink_mask, np.ones((5, 5), dtype=np.uint8), iterations=1)
    subtle = np.where((diff_rgb >= 8.0) & (ink_dilated == 0), diff_rgb, 0.0).astype(np.float32)
    return subtle, h, w


def _patch_bounds(bbox: NormBBox, w: int, h: int) -> tuple[int, int, int, int]:
    px1 = max(0, min(w - 1, int(math.floor(bbox.x1 * w))))
    py1 = max(0, min(h - 1, int(math.floor(bbox.y1 * h))))
    px2 = max(px1 + 1, min(w, int(math.ceil(bbox.x2 * w))))
    py2 = max(py1 + 1, min(h, int(math.ceil(bbox.y2 * h))))
    return px1, py1, px2, py2


def _is_border_flush_bezel(
    bbox: NormBBox,
    gray_work: npt.NDArray[np.float32],
    chroma_work: npt.NDArray[np.float32],
    subtle: npt.NDArray[np.float32],
) -> bool:
    """Reject 1px frame-edge-touching screen-bezel or edge-shadow strips."""
    if not (bbox.x1 <= 0.002 or bbox.x2 >= 0.998 or bbox.y1 <= 0.002 or bbox.y2 >= 0.998):
        return False
    h, w = gray_work.shape[:2]
    px1, py1, px2, py2 = _patch_bounds(bbox, w, h)
    mean_chroma = float(np.mean(chroma_work[py1:py2, px1:px2]))
    if mean_chroma >= 22.0:
        return False
    p95_subtle = float(np.percentile(subtle[py1:py2, px1:px2], 95))
    patch_gray = gray_work[py1:py2, px1:px2]
    mean_gray = float(np.mean(patch_gray))
    std_gray = float(np.std(patch_gray))
    is_thin_strip = (bbox.x2 - bbox.x1) <= 0.04 or (bbox.y2 - bbox.y1) <= 0.04
    return p95_subtle < 18.0 or std_gray < 14.0 or mean_gray < 105.0 or is_thin_strip


def _is_body_text_row_cluster(
    cluster: Sequence[tuple[float, NormBBox]],
    gray_work: npt.NDArray[np.float32],
    bg_gray_work: npt.NDArray[np.float32],
    chroma_work: npt.NDArray[np.float32],
) -> bool:
    """Reject matched clusters that represent normal body-text rows or solid dark UI bars."""
    if not cluster:
        return False
    h, w = gray_work.shape[:2]
    y_centers = [(b.y1 + b.y2) * 0.5 for _, b in cluster]
    heights = [b.y2 - b.y1 for _, b in cluster]
    mean_bh = sum(heights) / float(len(heights))
    single_horiz_band = (max(y_centers) - min(y_centers)) <= max(0.055, 1.5 * mean_bh)

    p95_diffs: list[float] = []
    high_ink_fracs: list[float] = []
    mean_chromas: list[float] = []
    gray_spans: list[float] = []
    chroma_spans: list[float] = []
    for _, bbox in cluster:
        px1, py1, px2, py2 = _patch_bounds(bbox, w, h)
        patch_gray = gray_work[py1:py2, px1:px2]
        patch_chroma = chroma_work[py1:py2, px1:px2]
        abs_diff = np.abs(bg_gray_work[py1:py2, px1:px2] - patch_gray)
        p95_diffs.append(float(np.percentile(abs_diff, 95)))
        high_ink_fracs.append(float(np.mean(abs_diff >= 100.0)))
        mean_chromas.append(float(np.mean(patch_chroma)))
        gray_spans.append(float(np.percentile(patch_gray, 95) - np.percentile(patch_gray, 5)))
        chroma_spans.append(
            float(np.percentile(patch_chroma, 95) - np.percentile(patch_chroma, 5))
        )

    med_p95 = float(np.median(p95_diffs))
    med_high_ink = float(np.median(high_ink_fracs))
    med_chroma = float(np.median(mean_chromas))
    # Reject flat smooth-background/vignetting drift patches with no real stroke contrast.
    if (
        float(np.median(gray_spans)) < 10.0
        and float(np.median(chroma_spans)) < 10.0
        and med_chroma < 14.0
    ):
        return True
    if single_horiz_band and med_p95 >= 40.0 and med_chroma < 14.0:
        return True
    if single_horiz_band and med_p95 >= 85.0 and med_chroma < 24.0:
        return True
    if med_high_ink >= 0.020 and med_p95 >= 64.0 and med_chroma < 12.0:
        return True
    return med_high_ink >= 0.30 and med_p95 >= 140.0 and med_chroma < 75.0


def _is_non_watermark_edge_cluster(
    cluster: Sequence[tuple[float, NormBBox]],
    subtle: npt.NDArray[np.float32],
    chroma_work: npt.NDArray[np.float32],
) -> bool:
    """Reject achromatic 1D edge/bezel/diagram-line or incoherent tiny-patch matches.

    Real repeated watermarks (even faint horizontal or vignetted ones) exhibit
    2D glyph stroke gradients across both axes and consistent signal amplitude
    across copies; screen-bezel shadows, flowchart borders, and moire fringes
    matched via zero-mean normalized cross-correlation are strongly 1D and vary
    wildly in amplitude across unrelated patches.
    """
    if not cluster:
        return False
    h, w = subtle.shape[:2]
    areas: list[float] = []
    scores: list[float] = []
    sub_means: list[float] = []
    nz_means: list[float] = []
    chromas: list[float] = []
    grad_isos: list[float] = []

    for score, bbox in cluster:
        px1, py1, px2, py2 = _patch_bounds(bbox, w, h)
        pw, ph = px2 - px1, py2 - py1
        ps = subtle[py1:py2, px1:px2]
        pc = chroma_work[py1:py2, px1:px2]
        areas.append(float(pw * ph))
        scores.append(float(score))
        sub_means.append(float(np.mean(ps)))
        nz_pixels = ps[ps >= 8.0]
        nz_means.append(float(np.mean(nz_pixels)) if nz_pixels.size else 0.0)
        chromas.append(float(np.mean(pc)))
        if pw >= 5 and ph >= 5:
            gx = cv2.Sobel(ps, cv2.CV_32F, 1, 0, ksize=3)
            gy = cv2.Sobel(ps, cv2.CV_32F, 0, 1, ksize=3)
            ex = float(np.sum(gx * gx))
            ey = float(np.sum(gy * gy))
            grad_isos.append(min(ex, ey) / max(ex, ey, 1e-6))

    med_chroma = float(np.median(chromas))
    if med_chroma >= 14.0:
        return False

    med_grad_iso = float(np.median(grad_isos)) if grad_isos else 1.0
    # Pure 1D achromatic lines/box borders/shadows carry almost all gradient
    # energy along a single axis (real text/logo glyphs stay >= 0.40).
    if grad_isos and med_grad_iso < 0.18:
        return True

    mean_amp = float(np.mean(sub_means))
    cv_amp = float(np.std(sub_means) / max(mean_amp, 1e-3))
    if cv_amp < 0.45:
        return False

    if grad_isos and med_grad_iso < 0.36:
        return True
    nz_mean_amp = float(np.mean(nz_means))
    cv_nz = float(np.std(nz_means) / max(nz_mean_amp, 1e-3))
    return (
        float(np.median(areas)) < 240.0
        and float(np.median(scores)) < 0.85
        and cv_nz >= 0.35
    )


def _is_diagram_box_cluster(
    cluster: Sequence[tuple[float, NormBBox]],
    gray_work: npt.NDArray[np.float32],
    bg_gray_work: npt.NDArray[np.float32],
    chroma_work: npt.NDArray[np.float32],
    protected_ocr_boxes: Sequence[NormBBox] = (),
) -> bool:
    """Reject achromatic bordered flowchart/diagram nodes with distinct internal labels.

    Unlike repeated grayscale boxed stamps/watermarks (whose native-resolution
    interior dark ink matches at NCC >= 0.80 across copies), flowchart nodes
    combine straight achromatic border lines with mutually dissimilar interior
    text ink (NCC < 0.60). Clusters overlapping ``protected_ocr_boxes`` are
    never suppressed.
    """
    if len(cluster) < 2:
        return False
    h, w = gray_work.shape[:2]
    chromas: list[float] = []
    row_lines: list[float] = []
    col_lines: list[float] = []
    dark_fracs: list[float] = []
    interior_inners: list[npt.NDArray[np.float32]] = []

    for _, bbox in cluster:
        if any(_bbox_overlap_min_frac(bbox, pbox) >= 0.05 for pbox in protected_ocr_boxes):
            return False
        px1, py1, px2, py2 = _patch_bounds(bbox, w, h)
        pw, ph = px2 - px1, py2 - py1
        if pw < 16 or ph < 16:
            return False
        pg = gray_work[py1:py2, px1:px2]
        bg = bg_gray_work[py1:py2, px1:px2]
        chromas.append(float(np.mean(chroma_work[py1:py2, px1:px2])))
        ink = np.clip(bg - pg, 0.0, 255.0)
        dark_fracs.append(float(np.mean(ink >= 55.0)))

        edges = cv2.Canny(np.clip(pg, 0, 255).astype(np.uint8), 40, 120) > 0
        row_lines.append(float(np.max(np.mean(edges, axis=1))))
        col_lines.append(float(np.max(np.mean(edges, axis=0))))

        # Crop inward 8% to exclude shared box perimeter and keep native-resolution text ink
        my = max(2, int(round(0.08 * ph)))
        mx = max(2, int(round(0.08 * pw)))
        inner = ink[my : ph - my, mx : pw - mx]
        if inner.size < 16:
            return False
        interior_inners.append(inner)

    if not (
        float(np.median(chromas)) < 14.0
        and float(np.median(row_lines)) >= 0.68
        and float(np.median(col_lines)) >= 0.25
        and float(np.median(dark_fracs)) >= 0.025
    ):
        return False

    # Compare native-resolution interior ink across copies (nearest resize only for ±1px rounding)
    ref_h, ref_w = interior_inners[0].shape
    interior_ink_vecs: list[npt.NDArray[np.float32]] = []
    for inner in interior_inners[:8]:
        aligned = (
            inner
            if inner.shape == (ref_h, ref_w)
            else cv2.resize(inner, (ref_w, ref_h), interpolation=cv2.INTER_NEAREST)
        ).astype(np.float32)
        centered = aligned - float(np.mean(aligned))
        norm = float(np.linalg.norm(centered))
        if norm < 1e-3:
            return False
        interior_ink_vecs.append(centered.ravel() / norm)

    pair_corrs: list[float] = []
    n_vecs = len(interior_ink_vecs)
    for i in range(n_vecs):
        for j in range(i + 1, n_vecs):
            pair_corrs.append(float(np.dot(interior_ink_vecs[i], interior_ink_vecs[j])))
    if not pair_corrs:
        return False
    return float(np.median(pair_corrs)) < 0.60


def detect_repeated_visual_marks(
    image: Image.Image,
    *,
    source: SourceRef,
    ocr_boxes: Sequence[OcrTextBox] = (),
    config: VisualDetectionConfig | None = None,
    cancel_token: CancelToken | None = None,
) -> list[PrivacyFinding]:
    """Detect low-contrast/colored repeated or diagonal visual watermarks on a frame."""
    _check_cancel(cancel_token)
    cfg = config or VisualDetectionConfig()
    if not cfg.enable_repeat:
        return []

    rgb_full = _pil_to_rgb_array(image)
    subtle, h, w = _compute_subtle_watermark_map(rgb_full)
    if subtle.size == 0 or float(np.max(subtle)) < 8.0:
        return []

    _check_cancel(cancel_token)

    rgb_work, _ = _resize_working(rgb_full, max_side=640)
    _, bg_gray_work = _estimate_background_rgb_and_gray(rgb_work)
    gray_work = cv2.cvtColor(rgb_work, cv2.COLOR_RGB2GRAY).astype(np.float32)
    c_max_w = np.maximum(np.maximum(rgb_work[:, :, 0], rgb_work[:, :, 1]), rgb_work[:, :, 2])
    c_min_w = np.minimum(np.minimum(rgb_work[:, :, 0], rgb_work[:, :, 1]), rgb_work[:, :, 2])
    chroma_work = (c_max_w - c_min_w).astype(np.float32)

    binary = (subtle >= 8.0).astype(np.uint8) * 255
    close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 5))
    grouped = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, close_kernel)
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)

    img_area = float(w * h)
    candidates: list[tuple[int, int, int, int, int]] = []
    for label_idx in range(1, num_labels):
        cx = int(stats[label_idx, cv2.CC_STAT_LEFT])
        cy = int(stats[label_idx, cv2.CC_STAT_TOP])
        cw = int(stats[label_idx, cv2.CC_STAT_WIDTH])
        ch = int(stats[label_idx, cv2.CC_STAT_HEIGHT])
        area = int(stats[label_idx, cv2.CC_STAT_AREA])
        if cw < 14 or ch < 8 or cw > int(0.55 * w) or ch > int(0.55 * h):
            continue
        if area < max(48, int(0.00025 * img_area)) or area > int(0.20 * img_area):
            continue
        # Reject long thin table gridlines / horizontal dividers
        if (cw > 8 * ch and ch <= 4) or (ch > 8 * cw and cw <= 4):
            continue
        seed_box = NormBBox.from_raw(cx / w, cy / h, (cx + cw) / w, (cy + ch) / h, min_span=1e-4)
        if seed_box is None or _is_border_flush_bezel(seed_box, gray_work, chroma_work, subtle):
            continue
        patch = subtle[cy : cy + ch, cx : cx + cw]
        nz_frac = float(np.count_nonzero(patch >= 8.0)) / float(cw * ch)
        if float(np.std(patch)) < 2.5 or not (0.04 <= nz_frac <= 0.92):
            continue
        candidates.append((area, cx, cy, cw, ch))

    candidates.sort(key=lambda item: (-item[0], item[2], item[1]))

    protected_ocr_boxes = [
        ob.bbox_norm for ob in ocr_boxes if _is_protected_ocr_text(ob.text, source)
    ]

    matched_detections: list[tuple[float, NormBBox]] = []
    covered_seeds: list[NormBBox] = []
    tested_seeds = 0
    for _, sx, sy, sw, sh in candidates[:16]:
        if tested_seeds >= 6:
            break
        _check_cancel(cancel_token)
        seed_norm = NormBBox.from_raw(sx / w, sy / h, (sx + sw) / w, (sy + sh) / h, min_span=1e-4)
        if seed_norm is None:
            continue
        if any(_bbox_iou(seed_norm, prev) >= 0.40 for prev in covered_seeds):
            continue
        tested_seeds += 1
        matches = _match_seed_locations(subtle, (sx, sy, sw, sh), match_threshold=0.68)
        filtered_matches = [
            (score, mbox)
            for score, mbox in matches
            if not _is_border_flush_bezel(mbox, gray_work, chroma_work, subtle)
        ]
        if (
            len(filtered_matches) >= cfg.min_repeat_tiles
            and not _is_body_text_row_cluster(
                filtered_matches, gray_work, bg_gray_work, chroma_work
            )
            and not _is_non_watermark_edge_cluster(
                filtered_matches, subtle, chroma_work
            )
            and not _is_diagram_box_cluster(
                filtered_matches,
                gray_work,
                bg_gray_work,
                chroma_work,
                protected_ocr_boxes,
            )
        ):
            for score, mbox in filtered_matches:
                matched_detections.append((score, mbox))
                covered_seeds.append(mbox)

    if not matched_detections:
        _check_cancel(cancel_token)
        fallback_hits = _detect_periodic_lattice_fallback(
            subtle,
            min_repeat_tiles=cfg.min_repeat_tiles,
        )
        filtered_fallback = [
            (score, mbox)
            for score, mbox in fallback_hits
            if not _is_border_flush_bezel(mbox, gray_work, chroma_work, subtle)
        ]
        if len(filtered_fallback) >= cfg.min_repeat_tiles and not _is_body_text_row_cluster(
            filtered_fallback, gray_work, bg_gray_work, chroma_work
        ):
            matched_detections = filtered_fallback

    if len(matched_detections) < cfg.min_repeat_tiles:
        return []

    deduped = _nms_detections(matched_detections, iou_threshold=0.30)
    if len(deduped) < cfg.min_repeat_tiles:
        return []

    findings: list[PrivacyFinding] = []
    for idx, (score, bbox) in enumerate(deduped):
        hits_protected = any(
            _bbox_overlap_min_frac(bbox, pbox) >= 0.10 for pbox in protected_ocr_boxes
        )
        if hits_protected:
            findings.append(
                _make_visual_finding(
                    index=idx,
                    source=source,
                    category=MarkCategory.PROTECTED,
                    detector_id="privacy.visual.repeat_protected",
                    confidence=max(score, 0.90),
                    bbox_norm=bbox,
                    policy_reason=ReasonCode.PROTECTED_MARK,
                    detail_key="repeat_protected_ocr",
                )
            )
        else:
            reason = (
                ReasonCode.LOW_CONFIDENCE if score < cfg.low_confidence_threshold else None
            )
            findings.append(
                _make_visual_finding(
                    index=idx,
                    source=source,
                    category=MarkCategory.VIS_REPEAT,
                    detector_id="privacy.visual.repeat",
                    confidence=score,
                    bbox_norm=bbox,
                    policy_reason=reason,
                    detail_key="repeat_tile",
                )
            )
    return findings


def _edge_magnitude(gray_u8: npt.NDArray[np.uint8]) -> npt.NDArray[np.float32]:
    gx = cv2.Sobel(gray_u8, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray_u8, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    return np.asarray(mag, dtype=np.float32)


def _load_local_template_gray(path_str: str) -> npt.NDArray[np.uint8] | None:
    try:
        cleaned = validate_local_template_path(path_str)
    except ValueError:
        return None
    path = Path(cleaned)
    if not path.is_file():
        return None
    try:
        with Image.open(path) as img:
            img.load()
            rgb = _pil_to_rgb_array(img)
    except Exception:
        return None
    if rgb.size == 0 or min(rgb.shape[:2]) < 6:
        return None
    return np.ascontiguousarray(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), dtype=np.uint8)


def _match_logo_template(
    img_gray: npt.NDArray[np.uint8],
    img_edge: npt.NDArray[np.float32],
    tmpl_gray_orig: npt.NDArray[np.uint8],
    *,
    threshold: float,
    cancel_token: CancelToken | None,
) -> list[tuple[float, NormBBox]]:
    ih, iw = img_gray.shape[:2]
    th0, tw0 = tmpl_gray_orig.shape[:2]
    candidates: list[tuple[float, NormBBox]] = []

    for scale in (0.5, 0.75, 1.0, 1.25, 1.5):
        _check_cancel(cancel_token)
        tw = int(round(tw0 * scale))
        th = int(round(th0 * scale))
        if tw < 12 or th < 12 or tw >= iw or th >= ih:
            continue
        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
        tmpl_g = np.asarray(
            cv2.resize(tmpl_gray_orig, (tw, th), interpolation=interp),
            dtype=np.uint8,
        )
        if float(np.std(tmpl_g)) < 2.0:
            continue
        res_g = cv2.matchTemplate(img_gray, tmpl_g, cv2.TM_CCOEFF_NORMED)

        tmpl_e = _edge_magnitude(tmpl_g)
        if float(np.std(tmpl_e)) >= 1.5:
            res_e = cv2.matchTemplate(img_edge, tmpl_e, cv2.TM_CCOEFF_NORMED)
            combined = 0.65 * res_g + 0.35 * res_e
        else:
            combined = res_g

        ys, xs = np.where((combined >= threshold) & (res_g >= threshold - 0.10))
        if len(xs) == 0:
            continue
        scores = combined[ys, xs]
        order = np.argsort(-scores)
        for idx in order[:64]:
            px = int(xs[idx])
            py = int(ys[idx])
            score = min(0.99, max(0.0, float(scores[idx])))
            box = NormBBox.from_raw(
                px / float(iw),
                py / float(ih),
                (px + tw) / float(iw),
                (py + th) / float(ih),
                min_span=1e-4,
            )
            if box is not None:
                candidates.append((score, box))

    return _nms_detections(candidates, iou_threshold=0.30)


def _is_in_emblem_zone(bbox: NormBBox) -> bool:
    """Strictly restrict emblem heuristic to corners, top header, and bottom footer."""
    in_header = bbox.y2 <= 0.14
    in_footer = bbox.y1 >= 0.86
    in_corner = (bbox.x2 <= 0.22 or bbox.x1 >= 0.78) and (
        bbox.y2 <= 0.22 or bbox.y1 >= 0.78
    )
    return in_header or in_footer or in_corner


def _has_horizontal_text_siblings(
    label_idx: int,
    cx: int,
    cy: int,
    cw: int,
    ch: int,
    components: Sequence[tuple[int, int, int, int, int, int]],
) -> bool:
    """Return ``True`` when a component belongs to a horizontal text row (>= 2 siblings)."""
    yc = cy + 0.5 * ch
    siblings = 0
    for o_idx, ox, oy, ow, oh, _ in components:
        if o_idx == label_idx:
            continue
        yc_o = oy + 0.5 * oh
        if abs(yc_o - yc) > 0.60 * ch:
            continue
        if not (0.45 * ch <= oh <= 2.2 * ch):
            continue
        x_overlap = min(cx + cw, ox + ow) - max(cx, ox)
        if x_overlap > 0.25 * min(cw, ow):
            continue
        h_gap = max(0, max(ox - (cx + cw), cx - (ox + ow)))
        if h_gap <= 6.0 * ch:
            siblings += 1
            if siblings >= 2:
                return True
    return False


def _detect_corner_header_footer_emblems(
    rgb_work: npt.NDArray[np.uint8],
) -> list[tuple[float, NormBBox]]:
    h, w = rgb_work.shape[:2]
    if min(h, w) < 40:
        return []

    bg_rgb, _ = _estimate_background_rgb_and_gray(rgb_work)
    bg_rgb_u8 = np.clip(bg_rgb, 0.0, 255.0).astype(np.uint8)
    diff_c = cv2.absdiff(rgb_work, bg_rgb_u8)
    fg_diff = np.maximum(np.maximum(diff_c[:, :, 0], diff_c[:, :, 1]), diff_c[:, :, 2])
    c_max = np.maximum(np.maximum(rgb_work[:, :, 0], rgb_work[:, :, 1]), rgb_work[:, :, 2])
    c_min = np.minimum(np.minimum(rgb_work[:, :, 0], rgb_work[:, :, 1]), rgb_work[:, :, 2])
    chroma = c_max - c_min

    img_area = float(w * h)
    close_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    detections: list[tuple[float, NormBBox]] = []

    branches: tuple[tuple[str, npt.NDArray[np.uint8]], ...] = (
        ("chroma", ((chroma >= 32) & (fg_diff >= 25)).astype(np.uint8) * 255),
        ("mono", ((fg_diff >= 45) & (chroma < 32)).astype(np.uint8) * 255),
    )

    for kind, raw_mask in branches:
        closed = cv2.morphologyEx(raw_mask, cv2.MORPH_CLOSE, close_kernel)
        num_labels, _, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
        components: list[tuple[int, int, int, int, int, int]] = []
        for label_idx in range(1, num_labels):
            cx = int(stats[label_idx, cv2.CC_STAT_LEFT])
            cy = int(stats[label_idx, cv2.CC_STAT_TOP])
            cw = int(stats[label_idx, cv2.CC_STAT_WIDTH])
            ch = int(stats[label_idx, cv2.CC_STAT_HEIGHT])
            area = int(stats[label_idx, cv2.CC_STAT_AREA])
            if cw >= 2 and ch >= 4 and area >= 8:
                components.append((label_idx, cx, cy, cw, ch, area))

        for label_idx, cx, cy, cw, ch, area in components:
            area_frac = float(cw * ch) / img_area
            if not (0.0015 <= area_frac <= 0.04):
                continue
            aspect = float(cw) / float(max(1, ch))
            fill_ratio = float(area) / float(max(1, cw * ch))

            if kind == "chroma":
                if not (0.35 <= aspect <= 4.5) or fill_ratio < 0.18:
                    continue
            else:
                if cx <= 1 or cy <= 1 or cx + cw >= w - 1 or cy + ch >= h - 1:
                    continue
                if not (0.55 <= aspect <= 1.80) or fill_ratio < 0.38 or ch < int(0.025 * h):
                    continue

            if _has_horizontal_text_siblings(label_idx, cx, cy, cw, ch, components):
                continue

            bbox = NormBBox.from_raw(
                cx / float(w),
                cy / float(h),
                (cx + cw) / float(w),
                (cy + ch) / float(h),
                min_span=1e-4,
            )
            if bbox is None or not _is_in_emblem_zone(bbox):
                continue
            if kind == "mono" and not (
                (bbox.x2 <= 0.18 or bbox.x1 >= 0.82)
                and (bbox.y2 <= 0.18 or bbox.y1 >= 0.82)
            ):
                continue

            if kind == "chroma":
                mean_chroma = float(np.mean(chroma[cy : cy + ch, cx : cx + cw]))
                conf = min(0.84, 0.68 + 0.15 * min(1.0, mean_chroma / 120.0))
            else:
                conf = 0.62
            detections.append((conf, bbox))

    return _nms_detections(detections, iou_threshold=0.30)


def detect_logo_candidates(
    image: Image.Image,
    *,
    source: SourceRef,
    config: VisualDetectionConfig | None = None,
    cancel_token: CancelToken | None = None,
) -> list[PrivacyFinding]:
    """Detect logos via local templates (fail-closed) and corner/header/footer emblems."""
    _check_cancel(cancel_token)
    cfg = config or VisualDetectionConfig()
    if not cfg.enable_logo:
        return []

    rgb_full = _pil_to_rgb_array(image)
    if min(rgb_full.shape[:2]) < 16:
        return []

    findings: list[PrivacyFinding] = []
    template_boxes: list[NormBBox] = []

    if cfg.logo_template_paths:
        # Downsample 0.5x for >1280px images only when all loaded templates are >=24px
        img_h, img_w = rgb_full.shape[:2]
        loaded_templates: list[tuple[int, npt.NDArray[np.uint8]]] = []
        for idx, raw_path in enumerate(cfg.logo_template_paths):
            _check_cancel(cancel_token)
            tmpl_gray = _load_local_template_gray(raw_path)
            if tmpl_gray is None:
                findings.append(
                    _make_visual_finding(
                        index=len(findings),
                        source=source,
                        category=MarkCategory.VIS_LOGO,
                        detector_id="privacy.visual.logo_template",
                        confidence=0.0,
                        bbox_norm=None,
                        policy_reason=ReasonCode.DETECTOR_UNAVAILABLE,
                        detail_key=f"missing_template_{idx}",
                    )
                )
            else:
                loaded_templates.append((idx, tmpl_gray))

        if loaded_templates:
            scale_factor = 1.0
            if max(img_w, img_h) > 1280 and all(
                min(t.shape[:2]) >= 24 for _, t in loaded_templates
            ):
                scale_factor = 0.5
            if scale_factor < 1.0:
                nw = max(16, int(round(img_w * scale_factor)))
                nh = max(16, int(round(img_h * scale_factor)))
                rgb_tmpl_in = cv2.resize(rgb_full, (nw, nh), interpolation=cv2.INTER_AREA)
            else:
                rgb_tmpl_in = rgb_full
            img_gray = cv2.cvtColor(rgb_tmpl_in, cv2.COLOR_RGB2GRAY).astype(np.uint8)
            img_edge = _edge_magnitude(img_gray)

            for tmpl_idx, tmpl_gray in loaded_templates:
                if scale_factor < 1.0:
                    tw = max(12, int(round(tmpl_gray.shape[1] * scale_factor)))
                    th = max(12, int(round(tmpl_gray.shape[0] * scale_factor)))
                    tmpl_scaled = np.asarray(
                        cv2.resize(tmpl_gray, (tw, th), interpolation=cv2.INTER_AREA),
                        dtype=np.uint8,
                    )
                else:
                    tmpl_scaled = tmpl_gray
                matches = _match_logo_template(
                    img_gray,
                    img_edge,
                    tmpl_scaled,
                    threshold=cfg.logo_match_threshold,
                    cancel_token=cancel_token,
                )
                for score, box in matches:
                    if any(_bbox_iou(box, prev) >= 0.30 for prev in template_boxes):
                        continue
                    template_boxes.append(box)
                    reason = (
                        ReasonCode.LOW_CONFIDENCE
                        if score < cfg.low_confidence_threshold
                        else None
                    )
                    findings.append(
                        _make_visual_finding(
                            index=len(findings),
                            source=source,
                            category=MarkCategory.VIS_LOGO,
                            detector_id="privacy.visual.logo_template",
                            confidence=score,
                            bbox_norm=box,
                            policy_reason=reason,
                            detail_key=f"template_{tmpl_idx}",
                        )
                    )

    _check_cancel(cancel_token)
    rgb_work, _ = _resize_working(rgb_full, max_side=640)
    emblems = _detect_corner_header_footer_emblems(rgb_work)
    for conf, ebox in emblems:
        if any(_bbox_iou(ebox, prev) >= 0.30 for prev in template_boxes):
            continue
        reason = ReasonCode.LOW_CONFIDENCE if conf < cfg.low_confidence_threshold else None
        findings.append(
            _make_visual_finding(
                index=len(findings),
                source=source,
                category=MarkCategory.VIS_LOGO,
                detector_id="privacy.visual.logo_emblem",
                confidence=conf,
                bbox_norm=ebox,
                policy_reason=reason,
                detail_key="emblem",
            )
        )

    return findings


def verify_dynamic_frame_identities(
    frames: Sequence[tuple[SourceRef, Sequence[PrivacyFinding]]],
    *,
    iou_threshold: float = 0.5,
) -> DynamicFrameCheckResult:
    """Verify visual/identity findings per frame against frame 0 without blind reuse (T08)."""
    if not frames:
        return DynamicFrameCheckResult()

    ref_source, ref_findings = frames[0]
    ref_key = ref_source.frame_id or ref_source.source_id
    per_frame: dict[str, tuple[PrivacyFinding, ...]] = {ref_key: tuple(ref_findings)}
    if len(frames) == 1:
        return DynamicFrameCheckResult(
            per_frame_findings=per_frame,
            dynamic_frame_ids=(),
            frame_identities_changed=False,
        )

    ref_by_cat: dict[MarkCategory, list[NormBBox]] = {}
    ref_all_boxes: list[NormBBox] = []
    for rf in ref_findings:
        if rf.bbox_norm is not None:
            ref_by_cat.setdefault(rf.category, []).append(rf.bbox_norm)
            ref_all_boxes.append(rf.bbox_norm)

    dynamic_ids: list[str] = []
    for frame_source, frame_findings in frames[1:]:
        frame_key = frame_source.frame_id or frame_source.source_id
        frame_out = list(frame_findings)
        frame_changed = False

        frame_by_cat: dict[MarkCategory, list[NormBBox]] = {}
        for ff in frame_findings:
            if ff.bbox_norm is not None:
                frame_by_cat.setdefault(ff.category, []).append(ff.bbox_norm)

        # 1. Findings newly appearing or moved to a different location on this frame
        for ff in frame_findings:
            if ff.bbox_norm is None:
                continue
            ref_pool = (
                ref_all_boxes
                if ff.category == MarkCategory.VIS_DYNAMIC
                else ref_by_cat.get(ff.category, [])
            )
            max_iou = max((_bbox_iou(ff.bbox_norm, rb) for rb in ref_pool), default=0.0)
            if max_iou < iou_threshold:
                frame_changed = True
                if ff.category != MarkCategory.VIS_DYNAMIC:
                    frame_out.append(
                        _make_visual_finding(
                            index=len(frame_out),
                            source=frame_source,
                            category=MarkCategory.VIS_DYNAMIC,
                            detector_id="privacy.visual.dynamic",
                            confidence=ff.confidence if ff.confidence is not None else 0.85,
                            bbox_norm=ff.bbox_norm,
                            policy_reason=ff.policy_reason,
                            detail_key=f"shifted_{ff.category.value}",
                        )
                    )

        # 2. Frame-0 findings that disappeared on this frame
        for cat, rboxes in ref_by_cat.items():
            f_pool = frame_by_cat.get(cat, [])
            for rb in rboxes:
                max_iou = max((_bbox_iou(rb, fb) for fb in f_pool), default=0.0)
                if max_iou < iou_threshold:
                    frame_changed = True
                    if not any(f.category == MarkCategory.VIS_DYNAMIC for f in frame_out):
                        frame_out.append(
                            _make_visual_finding(
                                index=len(frame_out),
                                source=frame_source,
                                category=MarkCategory.VIS_DYNAMIC,
                                detector_id="privacy.visual.dynamic",
                                confidence=0.80,
                                bbox_norm=None,
                                policy_reason=None,
                                detail_key=f"vanished_{cat.value}",
                            )
                        )
                    break

        if frame_changed:
            dynamic_ids.append(frame_key)
        per_frame[frame_key] = tuple(frame_out)

    return DynamicFrameCheckResult(
        per_frame_findings=per_frame,
        dynamic_frame_ids=tuple(dynamic_ids),
        frame_identities_changed=bool(dynamic_ids),
    )


def assess_content_overlap(
    image: Image.Image,
    redaction_boxes: Sequence[NormBBox],
    *,
    ocr_boxes: Sequence[OcrTextBox] = (),
    max_body_overlap_ratio: float = 0.25,
) -> tuple[tuple[OverlapAssessment, ...], float, bool]:
    """Assess foreground ink/text occlusion for candidate Z1 redaction rectangles."""
    if not redaction_boxes:
        return (), 1.0, False

    rgb_full = _pil_to_rgb_array(image)
    rgb, _ = _resize_working(rgb_full, max_side=640)
    h, w = rgb.shape[:2]
    if h <= 0 or w <= 0:
        return (), 1.0, False

    _, bg_gray = _estimate_background_rgb_and_gray(rgb)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    ink_mask = np.abs(gray - bg_gray) >= 75.0

    ocr_mask = np.zeros((h, w), dtype=bool)
    for obox in ocr_boxes:
        ox1 = max(0, min(w, int(math.floor(obox.bbox_norm.x1 * w))))
        oy1 = max(0, min(h, int(math.floor(obox.bbox_norm.y1 * h))))
        ox2 = max(ox1, min(w, int(math.ceil(obox.bbox_norm.x2 * w))))
        oy2 = max(oy1, min(h, int(math.ceil(obox.bbox_norm.y2 * h))))
        if ox2 > ox1 and oy2 > oy1:
            ocr_mask[oy1:oy2, ox1:ox2] = True

    content_mask = ink_mask | ocr_mask
    total_content = int(np.count_nonzero(content_mask))
    union_redaction = np.zeros((h, w), dtype=bool)

    assessments: list[OverlapAssessment] = []
    for box in redaction_boxes:
        px1 = max(0, min(w - 1, int(math.floor(box.x1 * w))))
        py1 = max(0, min(h - 1, int(math.floor(box.y1 * h))))
        px2 = max(px1 + 1, min(w, int(math.ceil(box.x2 * w))))
        py2 = max(py1 + 1, min(h, int(math.ceil(box.y2 * h))))

        union_redaction[py1:py2, px1:px2] = True
        box_area = float((px2 - px1) * (py2 - py1))
        box_content = int(np.count_nonzero(content_mask[py1:py2, px1:px2]))
        overlap_ratio = min(1.0, float(box_content) / box_area) if box_area > 0.0 else 0.0
        affected_ink_ratio = (
            min(1.0, float(box_content) / float(total_content)) if total_content > 0 else 0.0
        )
        overlaps_body = (
            overlap_ratio > max_body_overlap_ratio
            or affected_ink_ratio > max_body_overlap_ratio
        )
        assessments.append(
            OverlapAssessment(
                bbox_norm=box,
                overlap_ratio=overlap_ratio,
                overlaps_body=overlaps_body,
                affected_ink_ratio=affected_ink_ratio,
            )
        )

    if total_content > 0:
        occluded_total = int(np.count_nonzero(content_mask & union_redaction))
        body_retention = max(0.0, min(1.0, 1.0 - (float(occluded_total) / float(total_content))))
    else:
        body_retention = 1.0

    content_loss_triggered = any(a.overlaps_body for a in assessments) or (
        (1.0 - body_retention) > max_body_overlap_ratio
    )
    return tuple(assessments), body_retention, content_loss_triggered


def _extract_semantic_dictionary_and_rules(
    semantic_policy: Any | None,
) -> tuple[CustomPrivacyDictionary | None, tuple[str, ...], tuple[Any, ...]]:
    if semantic_policy is None:
        return None, (), ()
    if isinstance(semantic_policy, CustomPrivacyDictionary):
        return semantic_policy, (), ()
    sem = getattr(semantic_policy, "semantic", None)
    if sem is None and hasattr(semantic_policy, "config"):
        sem = getattr(semantic_policy.config, "semantic", None)
    if sem is None:
        sem = semantic_policy

    dictionary = CustomPrivacyDictionary(
        company_names=getattr(sem, "company_names", ()),
        person_names=getattr(sem, "person_names", ()),
        project_codes=getattr(sem, "project_codes", ()),
        internal_domains=getattr(sem, "internal_domains", ()),
        custom_terms=getattr(sem, "custom_terms", ()),
    )
    high_terms = tuple(getattr(sem, "high_sensitivity_terms", ()) or ())
    custom_rules = tuple(getattr(sem, "custom_rules", ()) or ())
    return dictionary, high_terms, custom_rules


def _evaluate_crop_ocr_findings(
    ocr_boxes: Sequence[OcrTextBox],
    *,
    crop_source: SourceRef,
    semantic_policy: Any | None,
) -> list[PrivacyFinding]:
    dictionary, high_terms, custom_rules = _extract_semantic_dictionary_and_rules(semantic_policy)
    findings: list[PrivacyFinding] = []
    for box_idx, obox in enumerate(ocr_boxes):
        if not obox.text:
            continue
        text_hits = detect_text_findings(
            obox.text,
            source=crop_source,
            dictionary=dictionary,
        )
        for hit_idx, tf in enumerate(text_hits):
            fid = f"crop_ocr_{crop_source.source_id}_{box_idx:02d}_{hit_idx:02d}"
            findings.append(
                tf.model_copy(
                    update={
                        "finding_id": fid,
                        "detector_id": f"privacy.visual.ocr:{tf.detector_id}",
                        "bbox_norm": obox.bbox_norm,
                    }
                )
            )
        if _is_protected_ocr_text(obox.text, crop_source) and not any(
            h.category == MarkCategory.PROTECTED for h in text_hits
        ):
            findings.append(
                _make_visual_finding(
                    index=len(findings),
                    source=crop_source,
                    category=MarkCategory.PROTECTED,
                    detector_id="privacy.visual.ocr:multilingual_protected",
                    confidence=0.95,
                    bbox_norm=obox.bbox_norm,
                    policy_reason=ReasonCode.PROTECTED_MARK,
                    detail_key=f"ocr_prot_{box_idx}",
                )
            )
        from video_scribe.privacy.semantic_engines import (
            iter_custom_rule_matches,
            normalize_text_for_detection,
        )

        normalized_box_text = normalize_text_for_detection(obox.text).normalized
        for term in high_terms:
            if term and normalize_text_for_detection(term).normalized.casefold() in (
                normalized_box_text.casefold()
            ):
                findings.append(
                    _make_visual_finding(
                        index=len(findings),
                        source=crop_source,
                        category=MarkCategory.SECRET_BODY,
                        detector_id="privacy.visual.ocr:high_sensitivity",
                        confidence=0.98,
                        bbox_norm=obox.bbox_norm,
                        policy_reason=ReasonCode.SECRET_BODY,
                        detail_key=f"ocr_hs_{box_idx}",
                    )
                )
        for rule in custom_rules:
            if next(iter_custom_rule_matches(rule, normalized_box_text), None) is not None:
                findings.append(
                    _make_visual_finding(
                        index=len(findings),
                        source=crop_source,
                        category=rule.category,
                        detector_id=f"privacy.visual.ocr:privacy.semantic.org_rule.{rule.rule_id}",
                        confidence=float(getattr(rule, "confidence", 0.96)),
                        bbox_norm=obox.bbox_norm,
                        policy_reason=getattr(rule, "policy_reason", None),
                        detail_key=f"ocr_rule_{rule.rule_id}_{box_idx}",
                    )
                )
    return findings


def _project_figure_unreadable_regions(
    *,
    frame_source: SourceRef,
    figure_bbox: NormBBox,
    frame_size: tuple[int, int],
    crop_size: tuple[int, int],
    frame_unreadable_regions: Sequence[NormBBox],
) -> list[NormBBox]:
    fw, fh = frame_size
    cw, ch = crop_size
    crop_step = CoordinateTransformStep(
        transform_id=f"fig_crop_{frame_source.source_id}",
        parent_transform_id=frame_source.transform_id,
        kind="figure_crop",
        src_size=(fw, fh),
        dst_size=(cw, ch),
        params={
            "crop_box_norm": [
                float(figure_bbox.x1),
                float(figure_bbox.y1),
                float(figure_bbox.x2),
                float(figure_bbox.y2),
            ]
        },
    )

    fpx1, fpy1 = figure_bbox.x1 * fw, figure_bbox.y1 * fh
    fpx2, fpy2 = figure_bbox.x2 * fw, figure_bbox.y2 * fh
    projected_regions: list[NormBBox] = []
    for region in frame_unreadable_regions:
        iw_px = min(fpx2, region.x2 * fw) - max(fpx1, region.x1 * fw)
        ih_px = min(fpy2, region.y2 * fh) - max(fpy1, region.y1 * fh)
        # 1-px floor/ceil rounding tolerance: edge-touching boxes do not trigger uncertainty.
        if iw_px <= 1.0 + 1e-6 or ih_px <= 1.0 + 1e-6:
            continue
        projected = transform_bbox_step(region, crop_step)
        if projected is None:
            continue
        if (projected.x2 - projected.x1) * cw <= 1.0 + 1e-6 or (
            projected.y2 - projected.y1
        ) * ch <= 1.0 + 1e-6:
            continue
        projected_regions.append(projected)
    return projected_regions


def inspect_cropped_figure_z1(
    crop_bytes: bytes,
    *,
    frame_source: SourceRef,
    figure_bbox: NormBBox,
    frame_size: tuple[int, int],
    frame_unreadable_regions: Sequence[NormBBox] = (),
    ocr_provider: LocalOcrProvider | None = None,
    visual_config: VisualDetectionConfig | None = None,
    semantic_policy: Any | None = None,
    cancel_token: CancelToken | None = None,
) -> FigureCropInspectionResult:
    """Re-verify a cropped Z1 figure asset for metadata, overlap uncertainty, and marks."""
    _check_cancel(cancel_token)
    crop_source = SourceRef(
        job_id=frame_source.job_id,
        source_id=f"{frame_source.source_id}_figcrop",
        frame_id=frame_source.frame_id,
        page_index=frame_source.page_index,
        timestamp_ms=frame_source.timestamp_ms,
        transform_id=frame_source.transform_id,
    )

    try:
        residual_meta = verify_image_metadata_clean(crop_bytes)
        with Image.open(io.BytesIO(crop_bytes)) as raw_crop:
            raw_crop.load()
            crop_size = raw_crop.size
            crop_img = raw_crop.convert("RGB")
    except Exception:
        return FigureCropInspectionResult(
            safe_to_emit=False,
            redaction_uncertain=True,
            projected_unreadable_regions=(),
            findings=(),
            reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
        )

    findings: list[PrivacyFinding] = []
    reasons: list[ReasonCode] = []
    safe_to_emit = True

    try:
        if residual_meta:
            safe_to_emit = False
            reasons.append(ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
            findings.extend(inspect_image_metadata(crop_bytes, source=crop_source))

        fw, fh = int(frame_size[0]), int(frame_size[1])
        cw, ch = int(crop_size[0]), int(crop_size[1])
        if fw <= 0 or fh <= 0 or cw <= 0 or ch <= 0:
            return FigureCropInspectionResult(
                safe_to_emit=False,
                redaction_uncertain=True,
                projected_unreadable_regions=(),
                findings=tuple(findings),
                reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
            )

        projected_regions = _project_figure_unreadable_regions(
            frame_source=frame_source,
            figure_bbox=figure_bbox,
            frame_size=(fw, fh),
            crop_size=(cw, ch),
            frame_unreadable_regions=frame_unreadable_regions,
        )

        _check_cancel(cancel_token)
        crop_ocr_boxes: Sequence[OcrTextBox] = ()
        if ocr_provider is not None:
            crop_ocr_boxes = ocr_provider(crop_img)
            findings.extend(
                _evaluate_crop_ocr_findings(
                    crop_ocr_boxes,
                    crop_source=crop_source,
                    semantic_policy=semantic_policy,
                )
            )

        _check_cancel(cancel_token)
        findings.extend(
            detect_repeated_visual_marks(
                crop_img,
                source=crop_source,
                ocr_boxes=crop_ocr_boxes,
                config=visual_config,
                cancel_token=cancel_token,
            )
        )
        findings.extend(
            detect_logo_candidates(
                crop_img,
                source=crop_source,
                config=visual_config,
                cancel_token=cancel_token,
            )
        )
    finally:
        crop_img.close()

    for finding in findings:
        if finding.category == MarkCategory.PROTECTED:
            safe_to_emit = False
            reasons.append(finding.policy_reason or ReasonCode.PROTECTED_MARK)
        elif finding.category == MarkCategory.SECRET_BODY:
            safe_to_emit = False
            reasons.append(finding.policy_reason or ReasonCode.SECRET_BODY)
        elif finding.policy_reason in {
            ReasonCode.DETECTOR_UNAVAILABLE,
            ReasonCode.UNSUPPORTED_FORMAT,
        }:
            safe_to_emit = False
            reasons.append(finding.policy_reason)

    return FigureCropInspectionResult(
        safe_to_emit=safe_to_emit,
        redaction_uncertain=bool(projected_regions),
        projected_unreadable_regions=tuple(projected_regions),
        findings=tuple(findings),
        reason_codes=tuple(dict.fromkeys(reasons)),
    )


@dataclass(frozen=True, slots=True)
class LayeredVisualInspectionReport:
    """Layered visual inspection combining legacy report, findings, and evidence."""

    report: VisualInspectionReport
    findings: tuple[PrivacyFinding, ...]
    evidences: tuple[DetectionEvidence, ...]


def _visual_artifact_sha256(image: Image.Image) -> str:
    rgb = _pil_to_rgb_array(image)
    return hashlib.sha256(np.ascontiguousarray(rgb).tobytes()).hexdigest()


def _base_visual_evidences(
    base_findings: Sequence[PrivacyFinding],
    *,
    source: SourceRef,
    artifact_sha256: str,
    policy_fingerprint: str,
) -> list[DetectionEvidence]:
    evidences: list[DetectionEvidence] = []
    for idx, finding in enumerate(base_findings):
        ev_id = finding.evidence_id or f"ev_vis_{finding.finding_id[:16]}_{idx:03d}"
        if finding.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE:
            support = SupportStatus.UNAVAILABLE
            obs = ObservationStatus.INCONCLUSIVE
            reasons: tuple[ReasonCode, ...] = (ReasonCode.DETECTOR_UNAVAILABLE,)
        else:
            support = SupportStatus.SUPPORTED
            obs = ObservationStatus.DETECTED
            reasons = (finding.policy_reason,) if finding.policy_reason is not None else ()
        evidences.append(
            DetectionEvidence(
                evidence_id=ev_id,
                source_ref=source,
                artifact_sha256=artifact_sha256,
                detector_id=finding.detector_id,
                detector_version=finding.detector_version,
                policy_fingerprint=policy_fingerprint,
                mark_category=finding.category,
                support_status=support,
                observation=obs,
                confidence=finding.confidence,
                coordinate_space="frame_norm" if finding.bbox_norm is not None else None,
                bbox=finding.bbox_norm,
                reason_codes=reasons,
            )
        )
    if not evidences:
        tag = hashlib.sha256(
            f"{source.job_id}|{source.source_id}|{source.frame_id or ''}|{artifact_sha256}".encode()
        ).hexdigest()
        evidences.append(
            DetectionEvidence(
                evidence_id=f"ev_vis_{tag[:16]}",
                source_ref=source,
                artifact_sha256=artifact_sha256,
                detector_id="privacy.visual.pixel",
                detector_version=_DETECTOR_VERSION,
                policy_fingerprint=policy_fingerprint,
                mark_category=MarkCategory.VIS_REPEAT,
                support_status=SupportStatus.SUPPORTED,
                observation=ObservationStatus.NOT_DETECTED,
                confidence=1.0,
                coordinate_space="frame_norm",
            )
        )
    return evidences


def _run_extra_visual_layers(
    image: Image.Image,
    *,
    source: SourceRef,
    ocr_boxes: Sequence[OcrTextBox],
    enable_qr_scan: bool,
    enable_ui_chrome_scan: bool,
    artifact_sha256: str,
    policy_fingerprint: str,
    qr_detector: QrBarcodeDetector | None = None,
    ui_chrome_detector: UiChromeIdentityDetector | None = None,
) -> tuple[list[PrivacyFinding], list[DetectionEvidence]]:
    extra_findings: list[PrivacyFinding] = []
    extra_evidences: list[DetectionEvidence] = []
    frame_id = source.frame_id or source.source_id
    if enable_qr_scan:
        qr = qr_detector or QrBarcodeDetector()
        qr_findings, qr_evidences = qr.detect_frame(
            image,
            frame_id=frame_id,
            artifact_sha256=artifact_sha256,
            policy_fingerprint=policy_fingerprint,
            source_ref=source,
        )
        extra_findings.extend(qr_findings)
        extra_evidences.extend(qr_evidences)
    if enable_ui_chrome_scan:
        ui = ui_chrome_detector or UiChromeIdentityDetector()
        ui_findings, ui_evidences = ui.detect_frame(
            image,
            frame_id=frame_id,
            artifact_sha256=artifact_sha256,
            policy_fingerprint=policy_fingerprint,
            source_ref=source,
            ocr_boxes=ocr_boxes,
        )
        extra_findings.extend(ui_findings)
        extra_evidences.extend(ui_evidences)
    return extra_findings, extra_evidences


def inspect_frame_visual(
    image: Image.Image,
    *,
    source: SourceRef,
    ocr_boxes: Sequence[OcrTextBox] = (),
    proposed_redaction_boxes: Sequence[NormBBox] = (),
    config: VisualDetectionConfig | None = None,
    cancel_token: CancelToken | None = None,
    enable_qr_scan: bool = False,
    enable_ui_chrome_scan: bool = False,
    artifact_sha256: str | None = None,
    policy_fingerprint: str = "default",
) -> VisualInspectionReport:
    """Convenience wrapper aggregating visual detectors and foreground overlap checks."""
    _check_cancel(cancel_token)
    cfg = config or VisualDetectionConfig()

    findings: list[PrivacyFinding] = []
    findings.extend(
        detect_repeated_visual_marks(
            image,
            source=source,
            ocr_boxes=ocr_boxes,
            config=cfg,
            cancel_token=cancel_token,
        )
    )
    findings.extend(
        detect_logo_candidates(
            image,
            source=source,
            config=cfg,
            cancel_token=cancel_token,
        )
    )

    if enable_qr_scan or enable_ui_chrome_scan:
        _check_cancel(cancel_token)
        sha256_val = artifact_sha256 or _visual_artifact_sha256(image)
        extra_findings, extra_evidences = _run_extra_visual_layers(
            image,
            source=source,
            ocr_boxes=ocr_boxes,
            enable_qr_scan=enable_qr_scan,
            enable_ui_chrome_scan=enable_ui_chrome_scan,
            artifact_sha256=sha256_val,
            policy_fingerprint=policy_fingerprint,
        )
        findings.extend(extra_findings)
        extra_unavailable = any(
            ev.support_status in {SupportStatus.UNAVAILABLE, SupportStatus.ERROR}
            for ev in extra_evidences
        )
    else:
        extra_unavailable = False

    detector_unavailable = extra_unavailable or any(
        f.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE for f in findings
    )

    overlaps: tuple[OverlapAssessment, ...] = ()
    body_retention = 1.0
    if proposed_redaction_boxes:
        _check_cancel(cancel_token)
        overlaps, body_retention, content_loss = assess_content_overlap(
            image,
            proposed_redaction_boxes,
            ocr_boxes=ocr_boxes,
            max_body_overlap_ratio=cfg.max_body_overlap_ratio,
        )
        if content_loss:
            worst = max(overlaps, key=lambda o: max(o.overlap_ratio, o.affected_ink_ratio))
            findings.append(
                _make_visual_finding(
                    index=len(findings),
                    source=source,
                    category=MarkCategory.UNKNOWN_MARK,
                    detector_id="privacy.visual.content_overlap",
                    confidence=1.0,
                    bbox_norm=worst.bbox_norm,
                    policy_reason=ReasonCode.CONTENT_LOSS,
                    detail_key="content_overlap",
                )
            )

    return VisualInspectionReport(
        findings=tuple(findings),
        overlaps=overlaps,
        body_retention_estimate=body_retention,
        detector_unavailable=detector_unavailable,
    )


def inspect_frame_visual_layered(
    image: Image.Image,
    *,
    source: SourceRef,
    ocr_boxes: Sequence[OcrTextBox] = (),
    proposed_redaction_boxes: Sequence[NormBBox] = (),
    config: VisualDetectionConfig | None = None,
    cancel_token: CancelToken | None = None,
    enable_qr_scan: bool = True,
    enable_ui_chrome_scan: bool = True,
    artifact_sha256: str | None = None,
    policy_fingerprint: str = "default",
    qr_detector: QrBarcodeDetector | None = None,
    ui_chrome_detector: UiChromeIdentityDetector | None = None,
) -> LayeredVisualInspectionReport:
    """Run layered local visual, QR/barcode, and UI chrome inspection with evidence."""
    _check_cancel(cancel_token)
    sha256_val = artifact_sha256 or _visual_artifact_sha256(image)
    base_report = inspect_frame_visual(
        image,
        source=source,
        ocr_boxes=ocr_boxes,
        proposed_redaction_boxes=proposed_redaction_boxes,
        config=config,
        cancel_token=cancel_token,
    )
    evidences = _base_visual_evidences(
        base_report.findings,
        source=source,
        artifact_sha256=sha256_val,
        policy_fingerprint=policy_fingerprint,
    )
    extra_findings, extra_evidences = _run_extra_visual_layers(
        image,
        source=source,
        ocr_boxes=ocr_boxes,
        enable_qr_scan=enable_qr_scan,
        enable_ui_chrome_scan=enable_ui_chrome_scan,
        artifact_sha256=sha256_val,
        policy_fingerprint=policy_fingerprint,
        qr_detector=qr_detector,
        ui_chrome_detector=ui_chrome_detector,
    )
    all_findings = (*base_report.findings, *extra_findings)
    all_evidences = (*evidences, *extra_evidences)
    detector_unavailable = base_report.detector_unavailable or any(
        ev.support_status in {SupportStatus.UNAVAILABLE, SupportStatus.ERROR}
        for ev in extra_evidences
    )
    combined_report = VisualInspectionReport(
        findings=all_findings,
        overlaps=base_report.overlaps,
        body_retention_estimate=base_report.body_retention_estimate,
        detector_unavailable=detector_unavailable,
    )
    return LayeredVisualInspectionReport(
        report=combined_report,
        findings=all_findings,
        evidences=all_evidences,
    )
