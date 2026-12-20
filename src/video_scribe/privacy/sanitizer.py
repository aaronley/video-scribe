"""Z1 frame preprocessing freeze, deterministic coordinate transform chain, and redaction."""

from __future__ import annotations

import hashlib
import math
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from video_scribe.cancellation import CancelToken
from video_scribe.privacy.metadata import (
    _maybe_register_heif,
    strip_image_metadata,
    verify_image_metadata_clean,
)
from video_scribe.privacy.models import (
    ManualRedactionBox,
    PreparedFrameArtifact,
    PrivacyPolicyError,
    PrivacyValidationError,
    SanitizationPlan,
    TextRedactionOp,
)
from video_scribe.privacy.watermark_cleaner import (
    WatermarkAttenuationMode,
    attenuate_faint_watermarks_pil,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    CoordinateTransformStep,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    ReasonCode,
    SanitizedArtifactRef,
    SourceRef,
)

if TYPE_CHECKING:
    from video_scribe.ingest.enhance import EnhanceMode

__all__ = [
    "LocalOcrProvider",
    "OcrTextBox",
    "sanitize_frame_to_z1",
    "sanitize_text",
    "transform_bbox_chain",
    "transform_bbox_step",
    "verify_transform_chain_consistency",
]

_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EXT_BY_FORMAT: dict[str, str] = {
    "PNG": "png",
    "JPEG": "jpg",
    "JPG": "jpg",
    "WEBP": "webp",
}


@dataclass(frozen=True, slots=True)
class OcrTextBox:
    """Normalized local OCR text region produced by an offline local OCR provider."""

    text: str
    bbox_norm: NormBBox
    confidence: float | None = None


LocalOcrProvider = Callable[[Image.Image], Sequence[OcrTextBox]]


def _apply_matrix_to_point(
    px: float,
    py: float,
    matrix: tuple[float, ...],
) -> tuple[float, float] | None:
    if len(matrix) == 6:
        nx = matrix[0] * px + matrix[1] * py + matrix[2]
        ny = matrix[3] * px + matrix[4] * py + matrix[5]
        return nx, ny
    if len(matrix) == 9:
        denom = matrix[6] * px + matrix[7] * py + matrix[8]
        if abs(denom) < 1e-9 or not math.isfinite(denom):
            return None
        nx = (matrix[0] * px + matrix[1] * py + matrix[2]) / denom
        ny = (matrix[3] * px + matrix[4] * py + matrix[5]) / denom
        return nx, ny
    raise ValueError(f"Unsupported matrix length {len(matrix)}; expected 6 or 9")


def _apply_exif_orientation_point(
    px: float,
    py: float,
    sw: float,
    sh: float,
    orientation: int,
) -> tuple[float, float]:
    if orientation == 1:
        return px, py
    if orientation == 2:
        return sw - px, py
    if orientation == 3:
        return sw - px, sh - py
    if orientation == 4:
        return px, sh - py
    if orientation == 5:
        return py, px
    if orientation == 6:
        return sh - py, px
    if orientation == 7:
        return sh - py, sw - px
    if orientation == 8:
        return py, sw - px
    return px, py


def _extract_crop_box_px(
    step: CoordinateTransformStep,
    sw: float,
    sh: float,
) -> tuple[float, float, float, float] | None:
    params = step.params
    if "crop_box_px" in params:
        raw = params["crop_box_px"]
        if isinstance(raw, list) and len(raw) == 4:
            return float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])
    if "crop_box_norm" in params:
        raw = params["crop_box_norm"]
        if isinstance(raw, list) and len(raw) == 4:
            return (
                float(raw[0]) * sw,
                float(raw[1]) * sh,
                float(raw[2]) * sw,
                float(raw[3]) * sh,
            )
    if "roi_norm" in params:
        raw = params["roi_norm"]
        if isinstance(raw, list) and len(raw) == 4:
            return (
                float(raw[0]) * sw,
                float(raw[1]) * sh,
                float(raw[2]) * sw,
                float(raw[3]) * sh,
            )
    if all(k in params for k in ("x1", "y1", "x2", "y2")):
        x1 = float(params["x1"])  # type: ignore[arg-type]
        y1 = float(params["y1"])  # type: ignore[arg-type]
        x2 = float(params["x2"])  # type: ignore[arg-type]
        y2 = float(params["y2"])  # type: ignore[arg-type]
        if params.get("unit") == "px" or max(abs(x1), abs(y1), abs(x2), abs(y2)) > 1.0:
            return x1, y1, x2, y2
        return x1 * sw, y1 * sh, x2 * sw, y2 * sh
    return None


def transform_bbox_step(
    bbox: NormBBox,
    step: CoordinateTransformStep,
) -> NormBBox | None:
    """Transform a normalized xyxy bounding box across one deterministic geometry step."""
    sw, sh = float(step.src_size[0]), float(step.src_size[1])
    dw, dh = float(step.dst_size[0]), float(step.dst_size[1])
    corners_px = (
        (bbox.x1 * sw, bbox.y1 * sh),
        (bbox.x2 * sw, bbox.y1 * sh),
        (bbox.x2 * sw, bbox.y2 * sh),
        (bbox.x1 * sw, bbox.y2 * sh),
    )

    mapped_px: list[tuple[float, float]] = []

    if step.matrix is not None:
        for px, py in corners_px:
            pt = _apply_matrix_to_point(px, py, step.matrix)
            if pt is not None:
                mapped_px.append(pt)
    elif step.kind == "exif_rotate":
        orient_raw = step.params.get("orientation", 1)
        orientation = int(orient_raw) if isinstance(orient_raw, (int, float, str)) else 1
        for px, py in corners_px:
            mapped_px.append(_apply_exif_orientation_point(px, py, sw, sh, orientation))
    elif step.kind in {"roi_crop", "figure_crop"}:
        crop = _extract_crop_box_px(step, sw, sh)
        if crop is None:
            return NormBBox.from_raw(bbox.x1, bbox.y1, bbox.x2, bbox.y2, min_span=1e-4)
        cx1, cy1, cx2, cy2 = crop
        cw = cx2 - cx1
        ch = cy2 - cy1
        if cw <= 1e-6 or ch <= 1e-6:
            return None
        sx = dw / cw
        sy = dh / ch
        for px, py in corners_px:
            mapped_px.append(((px - cx1) * sx, (py - cy1) * sy))
    elif step.kind == "enhance_deskew":
        angle_raw = step.params.get("angle_deg", step.params.get("skew_angle_deg", 0.0))
        angle_deg = float(angle_raw) if isinstance(angle_raw, (int, float)) else 0.0
        if abs(angle_deg) < 1e-6:
            return NormBBox.from_raw(bbox.x1, bbox.y1, bbox.x2, bbox.y2, min_span=1e-4)
        # Match cv2.getRotationMatrix2D((sw/2, sh/2), angle_deg, 1.0)
        rad = math.radians(angle_deg)
        alpha = math.cos(rad)
        beta = math.sin(rad)
        cx, cy = sw / 2.0, sh / 2.0
        mat = (
            alpha,
            beta,
            (1.0 - alpha) * cx - beta * cy,
            -beta,
            alpha,
            beta * cx + (1.0 - alpha) * cy,
        )
        for px, py in corners_px:
            pt = _apply_matrix_to_point(px, py, mat)
            if pt is not None:
                mapped_px.append(pt)
    elif step.kind == "resize":
        return NormBBox.from_raw(bbox.x1, bbox.y1, bbox.x2, bbox.y2, min_span=1e-4)
    elif step.kind == "dewarp_homography":
        # No homography matrix means identity.
        return NormBBox.from_raw(bbox.x1, bbox.y1, bbox.x2, bbox.y2, min_span=1e-4)

    if len(mapped_px) < 2:
        return None

    xs = [pt[0] / dw for pt in mapped_px]
    ys = [pt[1] / dh for pt in mapped_px]
    return NormBBox.from_raw(min(xs), min(ys), max(xs), max(ys), min_span=1e-4)


def transform_bbox_chain(
    bbox: NormBBox,
    steps: Sequence[CoordinateTransformStep],
) -> NormBBox | None:
    """Propagate a normalized bbox through an ordered sequence of transform steps."""
    current: NormBBox | None = bbox
    for step in steps:
        if current is None:
            return None
        current = transform_bbox_step(current, step)
    return current


def _validate_step_matrix(step: CoordinateTransformStep) -> None:
    matrix = step.matrix
    if matrix is None:
        return
    if len(matrix) not in (6, 9) or not all(math.isfinite(v) for v in matrix):
        raise PrivacyValidationError(
            f"Transform step {step.transform_id!r} has invalid or non-finite matrix",
            reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
        )
    if len(matrix) == 6:
        det = matrix[0] * matrix[4] - matrix[1] * matrix[3]
    else:
        m00, m01, m02, m10, m11, m12, m20, m21, m22 = matrix
        det = (
            m00 * (m11 * m22 - m12 * m21)
            - m01 * (m10 * m22 - m12 * m20)
            + m02 * (m10 * m21 - m11 * m20)
        )
    if not math.isfinite(det) or abs(det) <= 1e-12:
        raise PrivacyValidationError(
            f"Transform step {step.transform_id!r} has singular/degenerate matrix (det={det})",
            reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
        )


def _validate_crop_bounds(step: CoordinateTransformStep) -> None:
    if step.kind not in {"roi_crop", "figure_crop"}:
        return
    sw, sh = float(step.src_size[0]), float(step.src_size[1])
    params = step.params

    for norm_key in ("crop_box_norm", "roi_norm"):
        if norm_key in params:
            raw = params[norm_key]
            if not isinstance(raw, (list, tuple)) or len(raw) != 4:
                raise PrivacyValidationError(
                    f"Transform step {step.transform_id!r} has malformed {norm_key}",
                    reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                )
            vals = [float(v) for v in raw]
            if not all(math.isfinite(v) for v in vals):
                raise PrivacyValidationError(
                    f"Transform step {step.transform_id!r} has non-finite {norm_key}",
                    reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                )
            x1, y1, x2, y2 = vals
            if x1 < 0.0 or y1 < 0.0 or x2 > 1.0 or y2 > 1.0 or x2 <= x1 or y2 <= y1:
                raise PrivacyValidationError(
                    f"Transform step {step.transform_id!r} has invalid {norm_key} bounds {vals}",
                    reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                )

    if "crop_box_px" in params:
        raw_px = params["crop_box_px"]
        if not isinstance(raw_px, (list, tuple)) or len(raw_px) != 4:
            raise PrivacyValidationError(
                f"Transform step {step.transform_id!r} has malformed crop_box_px",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        vals_px = [float(v) for v in raw_px]
        if not all(math.isfinite(v) for v in vals_px):
            raise PrivacyValidationError(
                f"Transform step {step.transform_id!r} has non-finite crop_box_px",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        px1, py1, px2, py2 = vals_px
        if px1 < 0.0 or py1 < 0.0 or px2 > sw or py2 > sh or px2 <= px1 or py2 <= py1:
            raise PrivacyValidationError(
                f"Transform step {step.transform_id!r} has invalid crop_box_px bounds {vals_px}",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )

    if all(k in params for k in ("x1", "y1", "x2", "y2")):
        raw_xy = (params["x1"], params["y1"], params["x2"], params["y2"])
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in raw_xy):
            raise PrivacyValidationError(
                f"Transform step {step.transform_id!r} has non-numeric crop bounds",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        x1, y1, x2, y2 = (float(v) for v in raw_xy if isinstance(v, (int, float)))
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            raise PrivacyValidationError(
                f"Transform step {step.transform_id!r} has non-finite crop bounds",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        is_px = params.get("unit") == "px" or max(abs(x1), abs(y1), abs(x2), abs(y2)) > 1.0
        max_w = sw if is_px else 1.0
        max_h = sh if is_px else 1.0
        if x1 < 0.0 or y1 < 0.0 or x2 > max_w or y2 > max_h or x2 <= x1 or y2 <= y1:
            raise PrivacyValidationError(
                f"Transform step {step.transform_id!r} has invalid crop bounds",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )


def verify_transform_chain_consistency(steps: Sequence[CoordinateTransformStep]) -> None:
    """Validate dimension chaining, finite invertible matrices, and clean crop bounds."""
    for idx, step in enumerate(steps):
        if step.src_size[0] <= 0 or step.src_size[1] <= 0:
            raise PrivacyValidationError(
                f"Transform step {step.transform_id!r} must have positive src_size",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        if step.dst_size[0] <= 0 or step.dst_size[1] <= 0:
            raise PrivacyValidationError(
                f"Transform step {step.transform_id!r} must have positive dst_size",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        if idx > 0 and steps[idx - 1].dst_size != step.src_size:
            raise PrivacyValidationError(
                f"Transform chain dimension mismatch at step {idx} ({step.transform_id!r}): "
                f"prev dst_size={steps[idx - 1].dst_size} != src_size={step.src_size}",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        _validate_step_matrix(step)
        _validate_crop_bounds(step)


def _project_from_chain(
    bbox: NormBBox,
    chain: Sequence[CoordinateTransformStep],
    *,
    origin_transform_id: str | None = None,
) -> NormBBox | None:
    if not chain:
        return bbox
    if origin_transform_id is not None:
        for idx, step in enumerate(chain):
            if step.transform_id == origin_transform_id:
                return transform_bbox_chain(bbox, chain[idx + 1 :])
    return transform_bbox_chain(bbox, chain)


def _merge_boxes(boxes: Sequence[NormBBox]) -> tuple[NormBBox, ...]:
    """Deduplicate identical boxes while preserving deterministic order."""
    seen: set[tuple[float, float, float, float]] = set()
    out: list[NormBBox] = []
    for box in boxes:
        key = (
            round(box.x1, 6),
            round(box.y1, 6),
            round(box.x2, 6),
            round(box.y2, 6),
        )
        if key not in seen:
            seen.add(key)
            out.append(box)
    return tuple(out)


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def sanitize_frame_to_z1(
    image_path: Path,
    *,
    z1_dir: Path,
    source: SourceRef,
    policy_fingerprint: str,
    artifact_id: str | None = None,
    image_format: str = "PNG",
    quality: int = 92,
    enhance_mode: EnhanceMode | str = "auto",
    enable_deskew: bool = True,
    watermark_attenuation: WatermarkAttenuationMode | str = WatermarkAttenuationMode.OFF,
    max_image_long_edge: int | None = None,
    redaction_boxes: Sequence[NormBBox] = (),
    manual_boxes: Sequence[ManualRedactionBox] = (),
    upstream_transforms: Sequence[CoordinateTransformStep] = (),
    findings: Sequence[PrivacyFinding] = (),
    plan: SanitizationPlan | None = None,
    cancel_token: CancelToken | None = None,
    fill_color: tuple[int, int, int] = (0, 0, 0),
) -> PreparedFrameArtifact:
    """Read-only load Z0 image, freeze preprocessing & solid redactions, and write Z1 bytes."""
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()

    fmt = image_format.strip().upper()
    if fmt not in _EXT_BY_FORMAT:
        raise PrivacyValidationError(
            f"Unsupported Z1 image format: {image_format!r}",
            reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
        )
    ext = _EXT_BY_FORMAT[fmt]
    mime_fmt = "jpeg" if fmt in {"JPEG", "JPG"} else fmt.lower()
    content_type = f"image/{mime_fmt}"

    # Hard-reject PROTECTED / SECRET_BODY auto-masking bypasses
    all_findings = list(findings)
    if plan is not None:
        all_findings.extend(plan.findings)
        if plan.decision == PrivacyDecision.ALLOW and any(
            f.category in {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY} for f in plan.findings
        ):
            raise PrivacyPolicyError(
                "Sanitization plan cannot allow PROTECTED or SECRET_BODY marks",
                reason_codes=(ReasonCode.PROTECTED_MARK,),
                decision=PrivacyDecision.BLOCK,
            )

    for finding in all_findings:
        if finding.category == MarkCategory.PROTECTED and finding.bbox_norm is not None:
            raise PrivacyPolicyError(
                "Refusing to mask PROTECTED region for external release",
                reason_codes=(ReasonCode.PROTECTED_MARK,),
                decision=PrivacyDecision.BLOCK,
            )
        if finding.category == MarkCategory.SECRET_BODY and finding.bbox_norm is not None:
            raise PrivacyPolicyError(
                "Refusing to mask SECRET_BODY region for external release",
                reason_codes=(ReasonCode.SECRET_BODY,),
                decision=PrivacyDecision.BLOCK,
            )

    for box in manual_boxes:
        if box.category in {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}:
            raise PrivacyPolicyError(
                "ManualRedactionBox cannot target PROTECTED or SECRET_BODY categories",
                reason_codes=(ReasonCode.PROTECTED_MARK,),
                decision=PrivacyDecision.BLOCK,
            )
        if (
            box.frame_id is not None
            and source.frame_id is not None
            and box.frame_id != source.frame_id
        ):
            raise PrivacyValidationError(
                f"ManualRedactionBox frame_id={box.frame_id!r} mismatches "
                f"source.frame_id={source.frame_id!r}",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )

    _maybe_register_heif(image_path, None)

    try:
        with Image.open(image_path) as raw_img:
            raw_img.load()
            exif = raw_img.getexif()
            orientation = int(exif.get(0x0112, 1)) if exif else 1
            orig_size = raw_img.size
            if orientation != 1:
                oriented_img = ImageOps.exif_transpose(raw_img)
                cur_img = raw_img.copy() if oriented_img is raw_img else oriented_img
            else:
                cur_img = raw_img.copy()
    except (UnidentifiedImageError, OSError) as exc:
        raise PrivacyValidationError(
            f"Unable to read source image {image_path.name}: unsupported or unreadable",
            reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
        ) from exc

    local_steps: list[CoordinateTransformStep] = []
    parent_id: str | None = (
        upstream_transforms[-1].transform_id if upstream_transforms else source.transform_id
    )
    step_counter = 0

    def _next_transform_id(kind: str) -> str:
        nonlocal step_counter
        step_counter += 1
        return f"tf_{source.source_id}_{step_counter:02d}_{kind}"

    try:
        if orientation != 1 or cur_img.size != orig_size:
            tf_id = _next_transform_id("exif_rotate")
            local_steps.append(
                CoordinateTransformStep(
                    transform_id=tf_id,
                    parent_transform_id=parent_id,
                    kind="exif_rotate",
                    src_size=orig_size,
                    dst_size=cur_img.size,
                    params={"orientation": orientation},
                )
            )
            parent_id = tf_id

        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        # ADR-04 / RT-11: enhance (including deskew) inside Z1 BEFORE validation & freeze
        from video_scribe.ingest.enhance import EnhanceMode, enhance_pil_image

        parsed_enhance = (
            enhance_mode
            if isinstance(enhance_mode, EnhanceMode)
            else EnhanceMode(str(enhance_mode).strip().lower())
        )
        parsed_wm = (
            watermark_attenuation
            if isinstance(watermark_attenuation, WatermarkAttenuationMode)
            else WatermarkAttenuationMode(str(watermark_attenuation).strip().lower())
        )
        photo_enhanced = False
        if parsed_enhance != EnhanceMode.OFF:
            before_size = cur_img.size
            enhanced_img, enhance_res = enhance_pil_image(
                cur_img,
                mode=parsed_enhance,
                enable_deskew=enable_deskew,
                copy_if_unchanged=False,
            )
            ass_reasons = set(enhance_res.assessment.reasons)
            has_non_digital_photo_cues = (
                "dim_gray_paper" in ass_reasons
                and bool(
                    ass_reasons
                    & {
                        "uneven_illumination",
                        "periodic_moire_peaks",
                        "chromatic_moire",
                        "camera_sensor_texture",
                    }
                )
            )
            is_degenerate_or_digital = bool(
                ass_reasons
                & {
                    "empty_or_invalid",
                    "too_small",
                    "constant_image",
                    "digital_discrete_background",
                }
            )
            if (
                parsed_wm == WatermarkAttenuationMode.ON
                and parsed_enhance == EnhanceMode.AUTO
                and not enhance_res.applied
                and not enhance_res.assessment.is_dark_theme
                and not is_degenerate_or_digital
                and has_non_digital_photo_cues
                and enhance_res.assessment.paper_luminance <= 232.0
            ):
                if enhanced_img is not cur_img:
                    enhanced_img.close()
                enhanced_img, enhance_res = enhance_pil_image(
                    cur_img,
                    mode=EnhanceMode.ON,
                    enable_deskew=enable_deskew,
                    copy_if_unchanged=False,
                )
            if enhanced_img is not cur_img:
                cur_img.close()
                cur_img = enhanced_img
            photo_enhanced = bool(enhance_res.applied)
            if enhance_res.applied and enhance_res.deskew_matrix is not None:
                tf_id = _next_transform_id("enhance_deskew")
                local_steps.append(
                    CoordinateTransformStep(
                        transform_id=tf_id,
                        parent_transform_id=parent_id,
                        kind="enhance_deskew",
                        src_size=before_size,
                        dst_size=cur_img.size,
                        matrix=enhance_res.deskew_matrix,
                        params={"skew_angle_deg": float(enhance_res.skew_angle_deg)},
                    )
                )
                parent_id = tf_id

        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        if parsed_wm != WatermarkAttenuationMode.OFF:
            wm_img, _wm_res = attenuate_faint_watermarks_pil(
                cur_img,
                mode=parsed_wm,
                clean_moire_residuals=(
                    photo_enhanced and parsed_wm == WatermarkAttenuationMode.ON
                ),
                copy_if_unchanged=False,
                cancel_token=cancel_token,
            )
            if wm_img is not cur_img:
                cur_img.close()
                cur_img = wm_img

        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        # Optional resize inside Z1 before freeze
        if max_image_long_edge is not None and max_image_long_edge > 0:
            w, h = cur_img.size
            long_edge = max(w, h)
            if long_edge > max_image_long_edge:
                scale = float(max_image_long_edge) / float(long_edge)
                new_w = max(1, int(round(w * scale)))
                new_h = max(1, int(round(h * scale)))
                resized = cur_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                cur_img.close()
                cur_img = resized
                tf_id = _next_transform_id("resize")
                local_steps.append(
                    CoordinateTransformStep(
                        transform_id=tf_id,
                        parent_transform_id=parent_id,
                        kind="resize",
                        src_size=(w, h),
                        dst_size=(new_w, new_h),
                        params={"scale": scale, "max_long_edge": int(max_image_long_edge)},
                    )
                )
                parent_id = tf_id

        full_chain = tuple(upstream_transforms) + tuple(local_steps)
        verify_transform_chain_consistency(full_chain)

        # Project all authorized non-protected redaction boxes into Z1 coordinates
        projected_boxes: list[NormBBox] = []
        for rbox in redaction_boxes:
            mapped = _project_from_chain(rbox, full_chain, origin_transform_id=source.transform_id)
            if mapped is not None:
                projected_boxes.append(mapped)

        for mbox in manual_boxes:
            mapped = _project_from_chain(
                mbox.bbox_norm, full_chain, origin_transform_id=source.transform_id
            )
            if mapped is not None:
                projected_boxes.append(mapped)

        if plan is not None:
            for pbox in plan.image_redaction_boxes:
                mapped = _project_from_chain(
                    pbox, full_chain, origin_transform_id=source.transform_id
                )
                if mapped is not None:
                    projected_boxes.append(mapped)
            for pmbox in plan.manual_boxes:
                mapped = _project_from_chain(
                    pmbox.bbox_norm, full_chain, origin_transform_id=source.transform_id
                )
                if mapped is not None:
                    projected_boxes.append(mapped)

        for finding in all_findings:
            if finding.bbox_norm is None:
                continue
            mapped = _project_from_chain(
                finding.bbox_norm,
                full_chain,
                origin_transform_id=finding.source.transform_id,
            )
            if mapped is not None:
                projected_boxes.append(mapped)

        unreadable_regions = _merge_boxes(projected_boxes)

        # Solid opaque rectangular masking (no generative inpainting!)
        if cur_img.mode != "RGB":
            rgb_img = cur_img.convert("RGB")
            cur_img.close()
            cur_img = rgb_img

        if unreadable_regions:
            draw = ImageDraw.Draw(cur_img)
            img_w, img_h = cur_img.size
            for region in unreadable_regions:
                px1 = max(0, min(img_w - 1, int(math.floor(region.x1 * img_w))))
                py1 = max(0, min(img_h - 1, int(math.floor(region.y1 * img_h))))
                px2 = max(px1, min(img_w - 1, int(math.ceil(region.x2 * img_w)) - 1))
                py2 = max(py1, min(img_h - 1, int(math.ceil(region.y2 * img_h)) - 1))
                draw.rectangle((px1, py1, px2, py2), fill=fill_color)

        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        frozen_bytes = strip_image_metadata(cur_img, image_format=fmt, quality=quality)
    finally:
        cur_img.close()

    residual = verify_image_metadata_clean(frozen_bytes)
    if residual:
        raise PrivacyValidationError(
            f"Metadata stripping failed verification: {len(residual)} residual items",
            reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
        )

    sha256_hex = hashlib.sha256(frozen_bytes).hexdigest()
    final_artifact_id = artifact_id or f"z1_{source.source_id}_{sha256_hex[:12]}"
    if not _OPAQUE_ID_RE.fullmatch(final_artifact_id) or ".." in final_artifact_id:
        raise ValueError(f"artifact_id must be an opaque safe identifier: {final_artifact_id!r}")

    output_path = z1_dir / f"{final_artifact_id}.{ext}"
    _atomic_write_bytes(output_path, frozen_bytes)

    final_transform_id = full_chain[-1].transform_id if full_chain else source.transform_id
    artifact_ref = SanitizedArtifactRef(
        artifact_id=final_artifact_id,
        source_id=source.source_id,
        frame_id=source.frame_id,
        content_type=content_type,
        sha256=sha256_hex,
        size_bytes=len(frozen_bytes),
        policy_fingerprint=policy_fingerprint,
        transform_id=final_transform_id,
        unreadable_regions=unreadable_regions,
    )
    return PreparedFrameArtifact(
        artifact_ref=artifact_ref,
        output_path=output_path,
        frozen_bytes=frozen_bytes,
        transform_chain=full_chain,
        findings=tuple(all_findings),
        plan=plan,
    )


def sanitize_text(
    text: str,
    redactions: Sequence[TextRedactionOp],
) -> str:
    """Apply deterministic non-overlapping text redactions without altering structure."""
    if not text or not redactions:
        return text

    ordered = sorted(redactions, key=lambda op: (op.start, op.end))
    text_len = len(text)
    parts: list[str] = []
    cursor = 0
    for op in ordered:
        if op.start < 0 or op.end > text_len or op.start > op.end:
            raise PrivacyValidationError(
                f"TextRedactionOp span [{op.start}, {op.end}) out of bounds for len={text_len}",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        if op.start < cursor:
            raise PrivacyValidationError(
                "Overlapping TextRedactionOp entries are not allowed in sanitize_text",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )
        if op.start > cursor:
            parts.append(text[cursor : op.start])
        parts.append(op.replacement)
        cursor = op.end

    if cursor < text_len:
        parts.append(text[cursor:])
    return "".join(parts)
