"""Local offline QR & barcode privacy detector (Phase 15.5 H2 / H-ADR-04).

Lazy-imports optional ``zxingcpp`` (``video-scribe[privacy-qr]``) with zero
network access and falls back cleanly to OpenCV's ``QRCodeDetectorAruco`` +
``QRCodeDetector`` when ``zxingcpp`` is unavailable. Never writes decoded
QR/barcode payload contents into findings or evidence records.
"""

from __future__ import annotations

import hashlib
from typing import Any

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

from video_scribe.privacy.detectors.protocol import DetectorCapability
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    DetectionEvidence,
    MarkCategory,
    ObservationStatus,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
    SupportStatus,
)

__all__ = ["QrBarcodeDetector"]

_DETECTOR_VERSION_OPENCV = "opencv-qr-1.0.0"
_DETECTOR_ID_ZXING = "privacy.qr.zxing_cpp"
_DETECTOR_ID_OPENCV = "privacy.qr.opencv_aruco"
_DETECTOR_ID_NON_QR_UNSUPPORTED = "privacy.qr.non_qr_barcodes"


def _to_rgb_array(
    image: Image.Image | npt.NDArray[np.uint8],
    *,
    is_bgr: bool = False,
) -> npt.NDArray[np.uint8]:
    """Convert PIL Image or BGR/RGB NumPy array to contiguous RGB uint8."""
    if isinstance(image, Image.Image):
        if image.mode == "RGB":
            return np.ascontiguousarray(np.asarray(image, dtype=np.uint8))
        if image.mode in {"RGBA", "LA", "PA"} or (
            image.mode == "P" and "transparency" in image.info
        ):
            rgba = image.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.getchannel("A"))
            rgba.close()
            arr = np.ascontiguousarray(np.asarray(bg, dtype=np.uint8))
            bg.close()
            return arr
        converted = image.convert("RGB")
        arr = np.ascontiguousarray(np.asarray(converted, dtype=np.uint8))
        converted.close()
        return arr

    arr = np.asarray(image, dtype=np.uint8)
    if arr.ndim == 2:
        return np.ascontiguousarray(cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB))
    if arr.ndim == 3 and arr.shape[2] == 4:
        code = cv2.COLOR_BGRA2RGB if is_bgr else cv2.COLOR_RGBA2RGB
        return np.ascontiguousarray(cv2.cvtColor(arr, code))
    if arr.ndim == 3 and arr.shape[2] == 3:
        if is_bgr:
            return np.ascontiguousarray(cv2.cvtColor(arr, cv2.COLOR_BGR2RGB))
        return np.ascontiguousarray(arr)
    raise ValueError(f"Unsupported image shape for QR detection: {arr.shape!r}")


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


def _bbox_from_points(points: Any, width: int, height: int) -> NormBBox | None:
    if points is None or width <= 0 or height <= 0:
        return None
    try:
        arr = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    except (TypeError, ValueError):
        return None
    if arr.shape[0] < 2 or not np.all(np.isfinite(arr)):
        return None
    x1 = float(np.min(arr[:, 0])) / float(width)
    y1 = float(np.min(arr[:, 1])) / float(height)
    x2 = float(np.max(arr[:, 0])) / float(width)
    y2 = float(np.max(arr[:, 1])) / float(height)
    return NormBBox.from_raw(x1, y1, x2, y2, min_span=1e-4)


def _extract_zxing_bbox(item: Any, width: int, height: int) -> NormBBox | None:
    pos = getattr(item, "position", None)
    if pos is not None:
        corners = []
        for attr in ("top_left", "top_right", "bottom_right", "bottom_left"):
            pt = getattr(pos, attr, None)
            if pt is not None and hasattr(pt, "x") and hasattr(pt, "y"):
                corners.append((float(pt.x), float(pt.y)))
        if len(corners) >= 2:
            return _bbox_from_points(corners, width, height)
        if isinstance(pos, (tuple, list)):
            if len(pos) == 4 and all(isinstance(v, (int, float)) for v in pos):
                x1, y1, x2, y2 = (float(v) for v in pos)
                return NormBBox.from_raw(
                    x1 / width, y1 / height, x2 / width, y2 / height, min_span=1e-4
                )
            return _bbox_from_points(pos, width, height)
    raw_bbox = getattr(item, "bbox", None)
    if isinstance(raw_bbox, NormBBox):
        return raw_bbox
    if isinstance(raw_bbox, (tuple, list)) and len(raw_bbox) == 4:
        x1, y1, x2, y2 = (float(v) for v in raw_bbox)
        if max(abs(x1), abs(y1), abs(x2), abs(y2)) <= 1.0:
            return NormBBox.from_raw(x1, y1, x2, y2, min_span=1e-4)
        return NormBBox.from_raw(
            x1 / width, y1 / height, x2 / width, y2 / height, min_span=1e-4
        )
    return None


def _is_qr_candidate_patch(
    patch: npt.NDArray[np.uint8],
    gx_patch: npt.NDArray[np.float32],
    gy_patch: npt.NDArray[np.float32],
) -> bool:
    if patch.size == 0 or float(np.std(patch)) < 35.0:
        return False
    _, bw = cv2.threshold(patch, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    dark_frac = float(np.count_nonzero(bw == 0)) / float(bw.size)
    if not (0.20 <= dark_frac <= 0.80):
        return False
    ex = float(np.sum(gx_patch * gx_patch))
    ey = float(np.sum(gy_patch * gy_patch))
    if min(ex, ey) / max(ex, ey, 1e-6) < 0.40:
        return False
    row_trans = float(np.mean(np.sum(bw[:, 1:] != bw[:, :-1], axis=1)))
    col_trans = float(np.mean(np.sum(bw[1:, :] != bw[:-1, :], axis=0)))
    return row_trans >= 5.0 and col_trans >= 5.0


def _find_small_square_qr_candidates(rgb: npt.NDArray[np.uint8]) -> list[NormBBox]:
    """Detect small (<80px) dense square QR-like regions that OpenCV failed to decode."""
    h, w = rgb.shape[:2]
    if min(h, w) < 24:
        return []
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    edges = ((gx + gy) >= 90.0).astype(np.uint8) * 255
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)

    candidates: list[NormBBox] = []
    for idx in range(1, num_labels):
        cx = int(stats[idx, cv2.CC_STAT_LEFT])
        cy = int(stats[idx, cv2.CC_STAT_TOP])
        cw = int(stats[idx, cv2.CC_STAT_WIDTH])
        ch = int(stats[idx, cv2.CC_STAT_HEIGHT])
        area = int(stats[idx, cv2.CC_STAT_AREA])
        if min(cw, ch) < 16 or max(cw, ch) >= 88:
            continue
        aspect = float(cw) / float(max(1, ch))
        if not (0.72 <= aspect <= 1.38):
            continue
        if float(area) / float(cw * ch) < 0.45:
            continue
        patch = np.asarray(gray[cy : cy + ch, cx : cx + cw], dtype=np.uint8)
        if not _is_qr_candidate_patch(
            patch, gx[cy : cy + ch, cx : cx + cw], gy[cy : cy + ch, cx : cx + cw]
        ):
            continue
        bbox = NormBBox.from_raw(
            cx / float(w),
            cy / float(h),
            (cx + cw) / float(w),
            (cy + ch) / float(h),
            min_span=1e-4,
        )
        if bbox is not None:
            candidates.append(bbox)
    return candidates


def _run_opencv_detector(
    detector: Any,
    bgr: npt.NDArray[np.uint8],
    width: int,
    height: int,
) -> tuple[list[NormBBox | None], list[NormBBox]]:
    decoded_boxes: list[NormBBox | None] = []
    undecoded_boxes: list[NormBBox] = []
    try:
        multi = detector.detectAndDecodeMulti(bgr)
    except Exception:
        multi = None

    if isinstance(multi, tuple) and len(multi) >= 3:
        ok, texts, points = multi[0], multi[1], multi[2]
        if points is not None and len(points) > 0:
            text_list = list(texts) if texts is not None else []
            for idx, pts in enumerate(points):
                bbox = _bbox_from_points(pts, width, height)
                text_val = text_list[idx] if idx < len(text_list) else ""
                if ok and isinstance(text_val, str) and text_val:
                    decoded_boxes.append(bbox)
                elif bbox is not None:
                    undecoded_boxes.append(bbox)
            if decoded_boxes or undecoded_boxes:
                return decoded_boxes, undecoded_boxes

    try:
        single = detector.detectAndDecode(bgr)
    except Exception:
        return decoded_boxes, undecoded_boxes

    if isinstance(single, tuple) and len(single) >= 2:
        text_val, pts = single[0], single[1]
        if pts is not None and len(pts) > 0:
            bbox = _bbox_from_points(pts, width, height)
            if isinstance(text_val, str) and text_val:
                decoded_boxes.append(bbox)
            elif bbox is not None:
                undecoded_boxes.append(bbox)
    return decoded_boxes, undecoded_boxes


class QrBarcodeDetector:
    """Offline QR & barcode detector conforming to ``DetectorBackend``."""

    def __init__(
        self,
        *,
        zxing_module: Any | None = None,
        allow_zxing_import: bool = True,
    ) -> None:
        if zxing_module is not None:
            self._zxing: Any | None = zxing_module
        elif allow_zxing_import:
            try:
                import zxingcpp
            except ImportError:
                self._zxing = None
            else:
                self._zxing = zxingcpp
        else:
            self._zxing = None

        if self._zxing is not None:
            zxing_ver = str(getattr(self._zxing, "__version__", "unknown"))
            self._capability = DetectorCapability(
                detector_id=_DETECTOR_ID_ZXING,
                detector_version=f"zxing-cpp-{zxing_ver}",
                family="qr",
                supported_modalities=(
                    "image",
                    "qr",
                    "micro_qr",
                    "datamatrix",
                    "aztec",
                    "pdf417",
                    "barcode_1d",
                ),
                offline_capable=True,
                default_enabled=True,
                support_status=SupportStatus.SUPPORTED,
            )
        else:
            self._capability = DetectorCapability(
                detector_id=_DETECTOR_ID_OPENCV,
                detector_version=_DETECTOR_VERSION_OPENCV,
                family="qr",
                supported_modalities=("image", "qr"),
                offline_capable=True,
                default_enabled=True,
                support_status=SupportStatus.SUPPORTED,
            )

    @property
    def capability(self) -> DetectorCapability:
        return self._capability

    def is_available(self) -> bool:
        return self._zxing is not None or hasattr(cv2, "QRCodeDetector")

    def health_check(self) -> tuple[SupportStatus, str]:
        if self._zxing is not None:
            return SupportStatus.SUPPORTED, "zxing-cpp offline QR/barcode backend ready"
        if hasattr(cv2, "QRCodeDetectorAruco"):
            return (
                SupportStatus.SUPPORTED,
                "OpenCV QRCodeDetectorAruco ready (non-QR barcodes unsupported)",
            )
        if hasattr(cv2, "QRCodeDetector"):
            return (
                SupportStatus.SUPPORTED,
                "OpenCV QRCodeDetector ready (non-QR barcodes unsupported)",
            )
        return SupportStatus.UNAVAILABLE, "No QR backend available"

    def detect_frame(
        self,
        rgb_or_bgr_image: Image.Image | npt.NDArray[np.uint8],
        *,
        frame_id: str,
        artifact_sha256: str,
        policy_fingerprint: str,
        source_ref: SourceRef | None = None,
        job_id: str = "privacy_qr",
        source_id: str | None = None,
        is_bgr: bool = False,
    ) -> tuple[tuple[PrivacyFinding, ...], tuple[DetectionEvidence, ...]]:
        """Detect QR codes (and barcodes when zxingcpp is present) in a frame."""
        src = source_ref or SourceRef(
            job_id=job_id,
            source_id=source_id or frame_id,
            frame_id=frame_id,
        )
        rgb = _to_rgb_array(rgb_or_bgr_image, is_bgr=is_bgr)
        h, w = rgb.shape[:2]

        if self._zxing is not None:
            return self._detect_zxing_frame(
                rgb,
                width=w,
                height=h,
                source=src,
                artifact_sha256=artifact_sha256,
                policy_fingerprint=policy_fingerprint,
            )
        return self._detect_opencv_frame(
            rgb,
            width=w,
            height=h,
            source=src,
            artifact_sha256=artifact_sha256,
            policy_fingerprint=policy_fingerprint,
        )

    def _make_hit(
        self,
        *,
        source: SourceRef,
        artifact_sha256: str,
        policy_fingerprint: str,
        index: int,
        detail: str,
        bbox: NormBBox | None,
        confidence: float,
        observation: ObservationStatus,
        policy_reason: ReasonCode | None = None,
    ) -> tuple[PrivacyFinding, DetectionEvidence]:
        tag = _digest_tag(source, artifact_sha256, self._capability.detector_id, index, detail)
        ev_id = f"ev_qr_{tag[:16]}"
        reasons = (policy_reason,) if policy_reason is not None else ()
        evidence = DetectionEvidence(
            evidence_id=ev_id,
            source_ref=source,
            artifact_sha256=artifact_sha256,
            detector_id=self._capability.detector_id,
            detector_version=self._capability.detector_version,
            policy_fingerprint=policy_fingerprint,
            mark_category=MarkCategory.CODE_ID,
            support_status=SupportStatus.SUPPORTED,
            observation=observation,
            confidence=confidence,
            coordinate_space="frame_norm",
            bbox=bbox,
            reason_codes=reasons,
        )
        finding = PrivacyFinding(
            finding_id=f"qr_{tag[16:28]}_{index:03d}",
            source=source,
            category=MarkCategory.CODE_ID,
            confidence=confidence,
            detector_id=self._capability.detector_id,
            detector_version=self._capability.detector_version,
            bbox_norm=bbox,
            policy_reason=policy_reason,
            evidence_ref_id=f"ref_qr_{tag[28:44]}",
            evidence_id=ev_id,
        )
        return finding, evidence

    def _status_evidence(
        self,
        *,
        source: SourceRef,
        artifact_sha256: str,
        policy_fingerprint: str,
        detector_id: str,
        support_status: SupportStatus,
        observation: ObservationStatus,
        confidence: float | None = None,
        reason_codes: tuple[ReasonCode, ...] = (),
    ) -> DetectionEvidence:
        detail = f"{support_status.value}_{observation.value}"
        tag = _digest_tag(source, artifact_sha256, detector_id, 0, detail)
        return DetectionEvidence(
            evidence_id=f"ev_qr_{tag[:16]}",
            source_ref=source,
            artifact_sha256=artifact_sha256,
            detector_id=detector_id,
            detector_version=self._capability.detector_version,
            policy_fingerprint=policy_fingerprint,
            mark_category=MarkCategory.CODE_ID,
            support_status=support_status,
            observation=observation,
            confidence=confidence,
            coordinate_space="frame_norm",
            reason_codes=reason_codes,
        )

    def _detect_zxing_frame(
        self,
        rgb: npt.NDArray[np.uint8],
        *,
        width: int,
        height: int,
        source: SourceRef,
        artifact_sha256: str,
        policy_fingerprint: str,
    ) -> tuple[tuple[PrivacyFinding, ...], tuple[DetectionEvidence, ...]]:
        findings: list[PrivacyFinding] = []
        evidences: list[DetectionEvidence] = []
        zxing = self._zxing
        if zxing is None:
            return (), ()
        results = list(zxing.read_barcodes(rgb) or ())
        for idx, item in enumerate(results):
            if getattr(item, "valid", True) is False and not (
                getattr(item, "text", "") or getattr(item, "bytes", b"")
            ):
                continue
            fmt = str(getattr(item, "format", "barcode"))
            finding, evidence = self._make_hit(
                source=source,
                artifact_sha256=artifact_sha256,
                policy_fingerprint=policy_fingerprint,
                index=idx,
                detail=fmt,
                bbox=_extract_zxing_bbox(item, width, height),
                confidence=0.98,
                observation=ObservationStatus.DETECTED,
            )
            evidences.append(evidence)
            findings.append(finding)

        if not evidences:
            evidences.append(
                self._status_evidence(
                    source=source,
                    artifact_sha256=artifact_sha256,
                    policy_fingerprint=policy_fingerprint,
                    detector_id=self._capability.detector_id,
                    support_status=SupportStatus.SUPPORTED,
                    observation=ObservationStatus.NOT_DETECTED,
                    confidence=1.0,
                )
            )
        return tuple(findings), tuple(evidences)

    def _detect_opencv_frame(
        self,
        rgb: npt.NDArray[np.uint8],
        *,
        width: int,
        height: int,
        source: SourceRef,
        artifact_sha256: str,
        policy_fingerprint: str,
    ) -> tuple[tuple[PrivacyFinding, ...], tuple[DetectionEvidence, ...]]:
        bgr = np.asarray(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), dtype=np.uint8)
        decoded_boxes: list[NormBBox | None] = []
        undecoded_boxes: list[NormBBox] = []

        detectors: list[Any] = []
        if hasattr(cv2, "QRCodeDetectorAruco"):
            detectors.append(cv2.QRCodeDetectorAruco())
        if hasattr(cv2, "QRCodeDetector"):
            detectors.append(cv2.QRCodeDetector())

        for detector in detectors:
            dec, undec = _run_opencv_detector(detector, bgr, width, height)
            if dec:
                decoded_boxes = dec
                break
            undecoded_boxes.extend(undec)

        if not decoded_boxes and not undecoded_boxes:
            undecoded_boxes = _find_small_square_qr_candidates(rgb)

        findings: list[PrivacyFinding] = []
        evidences: list[DetectionEvidence] = []

        for idx, bbox in enumerate(decoded_boxes):
            finding, evidence = self._make_hit(
                source=source,
                artifact_sha256=artifact_sha256,
                policy_fingerprint=policy_fingerprint,
                index=idx,
                detail="decoded_qr",
                bbox=bbox,
                confidence=0.96,
                observation=ObservationStatus.DETECTED,
            )
            evidences.append(evidence)
            findings.append(finding)

        if not decoded_boxes and undecoded_boxes:
            for idx, bbox in enumerate(undecoded_boxes):
                finding, evidence = self._make_hit(
                    source=source,
                    artifact_sha256=artifact_sha256,
                    policy_fingerprint=policy_fingerprint,
                    index=idx,
                    detail="inconclusive_qr",
                    bbox=bbox,
                    confidence=0.45,
                    observation=ObservationStatus.INCONCLUSIVE,
                    policy_reason=ReasonCode.LOW_CONFIDENCE,
                )
                evidences.append(evidence)
                findings.append(finding)
        elif not decoded_boxes:
            evidences.append(
                self._status_evidence(
                    source=source,
                    artifact_sha256=artifact_sha256,
                    policy_fingerprint=policy_fingerprint,
                    detector_id=self._capability.detector_id,
                    support_status=SupportStatus.SUPPORTED,
                    observation=ObservationStatus.NOT_DETECTED,
                    confidence=0.90,
                )
            )

        evidences.append(
            self._status_evidence(
                source=source,
                artifact_sha256=artifact_sha256,
                policy_fingerprint=policy_fingerprint,
                detector_id=_DETECTOR_ID_NON_QR_UNSUPPORTED,
                support_status=SupportStatus.UNSUPPORTED,
                observation=ObservationStatus.INCONCLUSIVE,
                reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
            )
        )
        return tuple(findings), tuple(evidences)
