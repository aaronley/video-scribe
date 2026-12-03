"""Unit tests for Phase 15 Track 2A visual anonymization and transform-chain checks."""

from __future__ import annotations

import io
import time
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from video_scribe.cancellation import CancelToken, JobCancelledError
from video_scribe.privacy.metadata import strip_image_metadata
from video_scribe.privacy.models import (
    PrivacyValidationError,
    VisualDetectionConfig,
)
from video_scribe.privacy.sanitizer import (
    OcrTextBox,
    sanitize_frame_to_z1,
    verify_transform_chain_consistency,
)
from video_scribe.privacy.visual_detector import (
    assess_content_overlap,
    detect_logo_candidates,
    detect_repeated_visual_marks,
    inspect_cropped_figure_z1,
    inspect_frame_visual,
    verify_dynamic_frame_identities,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    CoordinateTransformStep,
    MarkCategory,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
)


def _source(source_id: str = "src_vis_01", frame_id: str = "f_001") -> SourceRef:
    return SourceRef(job_id="job_vis_01", source_id=source_id, frame_id=frame_id)


def _draw_clean_document(width: int = 1200, height: int = 900) -> Image.Image:
    """Create a synthetic document with dark multi-line text and a structured table."""
    canvas = np.full((height, width, 3), 252, dtype=np.uint8)
    # Title bar text
    cv2.putText(
        canvas,
        "Quarterly Engineering Architecture Review",
        (140, 120),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (20, 20, 20),
        2,
        cv2.LINE_AA,
    )
    # Multi-line dark body paragraphs
    lines = [
        "1. Streaming frame extraction maintains O(1) memory across long videos.",
        "2. Deterministic stitching preserves table structure and equations.",
        "3. Local preprocessing freezes sanitized artifacts before model egress.",
        "4. All transforms record finite invertible matrices and crop bounds.",
    ]
    for idx, line in enumerate(lines):
        cv2.putText(
            canvas,
            line,
            (140, 200 + idx * 45),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.7,
            (25, 25, 25),
            2,
            cv2.LINE_AA,
        )

    # Standard dark-bordered table with distinct cell values
    tx1, ty1, tx2, ty2 = 160, 420, 1020, 720
    cv2.rectangle(canvas, (tx1, ty1), (tx2, ty2), (35, 35, 35), 2)
    for r in range(1, 5):
        ry = ty1 + r * 60
        cv2.line(canvas, (tx1, ry), (tx2, ry), (60, 60, 60), 2)
    for c in (420, 720):
        cv2.line(canvas, (c, ty1), (c, ty2), (60, 60, 60), 2)

    rows = [
        ("Module", "Status", "Budget"),
        ("scanner", "active", "18 ms"),
        ("aligner", "verified", "42 ms"),
        ("healer", "passed", "15 ms"),
        ("exporter", "ready", "9 ms"),
    ]
    for r_idx, (c1, c2, c3) in enumerate(rows):
        y_pos = ty1 + r_idx * 60 + 38
        cv2.putText(canvas, c1, (tx1 + 20, y_pos), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (20, 20, 20), 2)
        cv2.putText(canvas, c2, (445, y_pos), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (20, 20, 20), 2)
        cv2.putText(canvas, c3, (745, y_pos), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (20, 20, 20), 2)

    return Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))


def _make_diagonal_tile(text: str = "INTERNAL", angle: float = 28.0) -> np.ndarray:
    tile = np.zeros((110, 220, 3), dtype=np.uint8)
    cv2.putText(
        tile,
        text,
        (16, 70),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.1,
        (255, 255, 255),
        3,
        cv2.LINE_AA,
    )
    center = (tile.shape[1] / 2.0, tile.shape[0] / 2.0)
    rot = cv2.getRotationMatrix2D(center, angle, 1.0)
    return cv2.warpAffine(tile, rot, (tile.shape[1], tile.shape[0]))


def _overlay_tiled_watermark(
    image: Image.Image,
    *,
    alpha: float = 0.22,
    tint: tuple[int, int, int] = (170, 120, 120),
    positions: tuple[tuple[int, int], ...] = (
        (120, 130),
        (680, 130),
        (380, 410),
        (120, 680),
        (680, 680),
    ),
) -> Image.Image:
    base = np.asarray(image.convert("RGB"), dtype=np.float32).copy()
    mask_tile = _make_diagonal_tile()[:, :, 0] > 40
    th, tw = mask_tile.shape
    for px, py in positions:
        y2 = min(base.shape[0], py + th)
        x2 = min(base.shape[1], px + tw)
        sub_mask = mask_tile[: y2 - py, : x2 - px]
        for ch in range(3):
            region = base[py:y2, px:x2, ch]
            region[sub_mask] = (1.0 - alpha) * region[sub_mask] + alpha * float(tint[ch])
    return Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))


def test_detect_repeated_visual_marks_and_clean_document_precision() -> None:
    clean = _draw_clean_document()
    clean_findings = detect_repeated_visual_marks(clean, source=_source("clean"))
    assert clean_findings == []

    watermarked = _overlay_tiled_watermark(clean)
    wm_findings = detect_repeated_visual_marks(watermarked, source=_source("wm"))
    assert len(wm_findings) >= 3
    assert all(f.category == MarkCategory.VIS_REPEAT for f in wm_findings)
    assert all(f.bbox_norm is not None for f in wm_findings)

    # Protected OCR overlap must upgrade overlapping repeated tile(s) to PROTECTED
    first_box = wm_findings[0].bbox_norm
    assert first_box is not None
    ocr_boxes = [
        OcrTextBox(text="CONFIDENTIAL", bbox_norm=first_box, confidence=0.95),
        OcrTextBox(
            text="Quarterly Engineering Architecture Review",
            bbox_norm=NormBBox(x1=0.10, y1=0.09, x2=0.65, y2=0.16),
            confidence=0.98,
        ),
    ]
    upgraded = detect_repeated_visual_marks(
        watermarked,
        source=_source("wm_prot"),
        ocr_boxes=ocr_boxes,
    )
    protected = [f for f in upgraded if f.category == MarkCategory.PROTECTED]
    assert len(protected) >= 1
    assert all(f.policy_reason == ReasonCode.PROTECTED_MARK for f in protected)


def test_detect_logo_candidates_template_missing_and_corner_vs_body_chart(tmp_path: Path) -> None:
    # Build document with a central body chart AND a top-right colored corner emblem
    canvas = np.full((900, 1200, 3), 252, dtype=np.uint8)
    # Central body bar chart (must NOT be classified as a logo)
    cv2.rectangle(canvas, (320, 250), (880, 680), (40, 40, 40), 2)
    cv2.rectangle(canvas, (380, 400), (450, 660), (220, 90, 40), -1)
    cv2.rectangle(canvas, (500, 320), (570, 660), (40, 160, 210), -1)
    cv2.rectangle(canvas, (620, 450), (690, 660), (60, 180, 90), -1)
    cv2.rectangle(canvas, (740, 360), (810, 660), (190, 70, 150), -1)

    # Top-right compact emblem (inside corner/header zone)
    emblem = np.full((72, 72, 3), 252, dtype=np.uint8)
    cv2.circle(emblem, (36, 36), 30, (20, 90, 210), -1)
    cv2.putText(emblem, "A", (24, 48), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (255, 255, 255), 3)
    canvas[28:100, 1080:1152] = emblem

    frame_img = Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))

    # 1. Heuristic mode (no template): detects corner emblem, ignores central chart
    heuristic_findings = detect_logo_candidates(frame_img, source=_source("logo_heur"))
    assert len(heuristic_findings) >= 1
    assert all(f.category == MarkCategory.VIS_LOGO for f in heuristic_findings)
    for f in heuristic_findings:
        assert f.bbox_norm is not None
        # Ensure central chart [0.27..0.73, 0.28..0.75] is not flagged
        in_center = (
            0.25 < f.bbox_norm.x1
            and f.bbox_norm.x2 < 0.76
            and 0.25 < f.bbox_norm.y1
            and f.bbox_norm.y2 < 0.78
        )
        assert not in_center

    # 2. Template matching mode
    tmpl_path = tmp_path / "acme_logo.png"
    Image.fromarray(cv2.cvtColor(emblem, cv2.COLOR_BGR2RGB)).save(tmpl_path)
    cfg_tmpl = VisualDetectionConfig(logo_template_paths=(str(tmpl_path),))
    tmpl_findings = detect_logo_candidates(frame_img, source=_source("logo_tmpl"), config=cfg_tmpl)
    matched = [f for f in tmpl_findings if f.detector_id == "privacy.visual.logo_template"]
    assert len(matched) == 1
    assert matched[0].bbox_norm is not None
    assert matched[0].bbox_norm.x1 > 0.85 and matched[0].bbox_norm.y2 < 0.15

    # 3. Missing / unreadable template fails closed with DETECTOR_UNAVAILABLE
    cfg_missing = VisualDetectionConfig(logo_template_paths=(str(tmp_path / "does_not_exist.png"),))
    missing_findings = detect_logo_candidates(
        frame_img, source=_source("logo_missing"), config=cfg_missing
    )
    unavail = [f for f in missing_findings if f.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE]
    assert len(unavail) == 1
    assert unavail[0].confidence == 0.0
    assert unavail[0].detector_id == "privacy.visual.logo_template"


def test_verify_dynamic_frame_identities_t08() -> None:
    s0 = SourceRef(job_id="job_dyn", source_id="src_0", frame_id="f_000")
    s1 = SourceRef(job_id="job_dyn", source_id="src_1", frame_id="f_001")
    s2 = SourceRef(job_id="job_dyn", source_id="src_2", frame_id="f_002")

    static_box = NormBBox(x1=0.05, y1=0.05, x2=0.20, y2=0.12)
    moved_box = NormBBox(x1=0.65, y1=0.80, x2=0.85, y2=0.90)

    f0 = [
        PrivacyFinding(
            finding_id="f0_logo",
            source=s0,
            category=MarkCategory.VIS_LOGO,
            confidence=0.90,
            detector_id="privacy.visual.logo_template",
            detector_version="1.0.0",
            bbox_norm=static_box,
        )
    ]
    # Frame 1 matches frame 0 identically
    f1 = [
        PrivacyFinding(
            finding_id="f1_logo",
            source=s1,
            category=MarkCategory.VIS_LOGO,
            confidence=0.90,
            detector_id="privacy.visual.logo_template",
            detector_version="1.0.0",
            bbox_norm=static_box,
        )
    ]
    # Frame 2 adds/moves a box to a new location
    f2 = [
        PrivacyFinding(
            finding_id="f2_logo",
            source=s2,
            category=MarkCategory.VIS_LOGO,
            confidence=0.90,
            detector_id="privacy.visual.logo_template",
            detector_version="1.0.0",
            bbox_norm=static_box,
        ),
        PrivacyFinding(
            finding_id="f2_new_badge",
            source=s2,
            category=MarkCategory.TEXT_ENTITY,
            confidence=0.95,
            detector_id="privacy.visual.ocr:email",
            detector_version="1.0.0",
            bbox_norm=moved_box,
        ),
    ]

    result = verify_dynamic_frame_identities([(s0, f0), (s1, f1), (s2, f2)], iou_threshold=0.5)
    assert result.frame_identities_changed is True
    assert result.dynamic_frame_ids == ("f_002",)
    f2_dyn = [
        f for f in result.per_frame_findings["f_002"] if f.category == MarkCategory.VIS_DYNAMIC
    ]
    assert len(f2_dyn) == 1
    assert f2_dyn[0].bbox_norm == moved_box


def test_assess_content_overlap_margin_vs_body_table() -> None:
    doc_img = _draw_clean_document()

    # Margin redaction box (no body ink)
    margin_box = NormBBox(x1=0.01, y1=0.01, x2=0.08, y2=0.08)
    assessments_ok, retention_ok, loss_ok = assess_content_overlap(
        doc_img,
        [margin_box],
        max_body_overlap_ratio=0.25,
    )
    assert len(assessments_ok) == 1
    assert assessments_ok[0].overlaps_body is False
    assert retention_ok >= 0.99
    assert loss_ok is False

    # Box covering major portion of table + body text
    table_box = NormBBox(x1=0.12, y1=0.45, x2=0.86, y2=0.82)
    assessments_loss, retention_loss, loss_triggered = assess_content_overlap(
        doc_img,
        [table_box],
        ocr_boxes=[
            OcrTextBox(
                text="Module Status Budget",
                bbox_norm=NormBBox(x1=0.14, y1=0.47, x2=0.80, y2=0.78),
            )
        ],
        max_body_overlap_ratio=0.25,
    )
    assert len(assessments_loss) == 1
    assert assessments_loss[0].overlaps_body is True
    assert retention_loss < 0.75
    assert loss_triggered is True


def test_inspect_cropped_figure_z1_uncertainty_and_safety() -> None:
    frame_size = (1000, 1000)
    figure_bbox = NormBBox(x1=0.50, y1=0.20, x2=0.90, y2=0.80)

    clean_crop = Image.new("RGB", (400, 600), (250, 250, 250))
    crop_bytes = strip_image_metadata(clean_crop, image_format="PNG")

    # 1. Exact edge-touching & 1-px floor/ceil tolerance -> redaction_uncertain=False
    touching_region = NormBBox(x1=0.10, y1=0.20, x2=0.50, y2=0.80)
    rounding_bleed_region = NormBBox(x1=0.10, y1=0.20, x2=0.501, y2=0.80)
    res_touch = inspect_cropped_figure_z1(
        crop_bytes,
        frame_source=_source("fig_touch"),
        figure_bbox=figure_bbox,
        frame_size=frame_size,
        frame_unreadable_regions=(touching_region, rounding_bleed_region),
    )
    assert res_touch.safe_to_emit is True
    assert res_touch.redaction_uncertain is False
    assert res_touch.projected_unreadable_regions == ()

    # 2. Genuine overlap -> redaction_uncertain=True with projected box
    overlap_region = NormBBox(x1=0.45, y1=0.35, x2=0.65, y2=0.50)
    res_overlap = inspect_cropped_figure_z1(
        crop_bytes,
        frame_source=_source("fig_ov"),
        figure_bbox=figure_bbox,
        frame_size=frame_size,
        frame_unreadable_regions=(overlap_region,),
    )
    assert res_overlap.safe_to_emit is True
    assert res_overlap.redaction_uncertain is True
    assert len(res_overlap.projected_unreadable_regions) == 1
    proj = res_overlap.projected_unreadable_regions[0]
    assert proj.x1 == pytest.approx(0.0, abs=1e-3)
    assert proj.x2 == pytest.approx((0.65 - 0.50) / 0.40, abs=1e-3)

    # 3. Residual EXIF metadata in crop -> safe_to_emit=False & RESIDUAL_SENSITIVE_CONTENT
    exif = Image.Exif()
    exif[0x010F] = "CameraModelSecret"
    exif_buf = io.BytesIO()
    clean_crop.save(exif_buf, format="JPEG", exif=exif.tobytes())
    res_exif = inspect_cropped_figure_z1(
        exif_buf.getvalue(),
        frame_source=_source("fig_exif"),
        figure_bbox=figure_bbox,
        frame_size=frame_size,
    )
    assert res_exif.safe_to_emit is False
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in res_exif.reason_codes

    # 4. PROTECTED OCR text inside crop -> safe_to_emit=False
    res_prot = inspect_cropped_figure_z1(
        crop_bytes,
        frame_source=_source("fig_prot"),
        figure_bbox=figure_bbox,
        frame_size=frame_size,
        ocr_provider=lambda _img: [
            OcrTextBox(
                text="CONFIDENTIAL DIAGRAM",
                bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.8, y2=0.2),
            )
        ],
    )
    assert res_prot.safe_to_emit is False
    assert ReasonCode.PROTECTED_MARK in res_prot.reason_codes


def test_verify_transform_chain_consistency_and_sanitizer_enforcement(tmp_path: Path) -> None:
    valid_chain = (
        CoordinateTransformStep(
            transform_id="s1_dewarp",
            kind="dewarp_homography",
            src_size=(1200, 900),
            dst_size=(1000, 800),
            matrix=(1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0),
        ),
        CoordinateTransformStep(
            transform_id="s2_deskew",
            parent_transform_id="s1_dewarp",
            kind="enhance_deskew",
            src_size=(1000, 800),
            dst_size=(1000, 800),
            matrix=(0.999, 0.04, -10.0, -0.04, 0.999, 10.0),
        ),
        CoordinateTransformStep(
            transform_id="s3_resize",
            parent_transform_id="s2_deskew",
            kind="resize",
            src_size=(1000, 800),
            dst_size=(500, 400),
        ),
        CoordinateTransformStep(
            transform_id="s4_crop",
            parent_transform_id="s3_resize",
            kind="figure_crop",
            src_size=(500, 400),
            dst_size=(200, 200),
            params={"crop_box_norm": [0.1, 0.2, 0.5, 0.7]},
        ),
    )
    verify_transform_chain_consistency(valid_chain)

    # Mismatched src/dst size
    bad_size = (
        valid_chain[0],
        CoordinateTransformStep(
            transform_id="bad_resize",
            kind="resize",
            src_size=(999, 800),
            dst_size=(500, 400),
        ),
    )
    with pytest.raises(PrivacyValidationError):
        verify_transform_chain_consistency(bad_size)

    # Singular 3x3 matrix
    singular_h = (
        CoordinateTransformStep(
            transform_id="sing_h",
            kind="dewarp_homography",
            src_size=(800, 600),
            dst_size=(800, 600),
            matrix=(1.0, 0.0, 0.0, 2.0, 0.0, 0.0, 0.0, 0.0, 1.0),
        ),
    )
    with pytest.raises(PrivacyValidationError):
        verify_transform_chain_consistency(singular_h)

    # Out-of-bounds crop_box_norm
    bad_crop = (
        CoordinateTransformStep(
            transform_id="bad_crop",
            kind="figure_crop",
            src_size=(800, 600),
            dst_size=(400, 300),
            params={"crop_box_norm": [-0.05, 0.1, 0.5, 0.5]},
        ),
    )
    with pytest.raises(PrivacyValidationError):
        verify_transform_chain_consistency(bad_crop)

    # sanitize_frame_to_z1 enforces verify_transform_chain_consistency
    z0_path = tmp_path / "z0.png"
    Image.new("RGB", (800, 600), (255, 255, 255)).save(z0_path)
    with pytest.raises(PrivacyValidationError):
        sanitize_frame_to_z1(
            z0_path,
            z1_dir=tmp_path / "z1",
            source=_source("san_bad"),
            policy_fingerprint="fp_001",
            enhance_mode="off",
            upstream_transforms=singular_h,
        )


def test_cancel_token_and_1080p_cpu_latency() -> None:
    img_1080p = _overlay_tiled_watermark(_draw_clean_document(1920, 1080))
    cancelled = CancelToken()
    cancelled.cancel("cancelled", "stop")

    with pytest.raises(JobCancelledError):
        detect_repeated_visual_marks(img_1080p, source=_source("c1"), cancel_token=cancelled)
    with pytest.raises(JobCancelledError):
        detect_logo_candidates(img_1080p, source=_source("c2"), cancel_token=cancelled)
    with pytest.raises(JobCancelledError):
        inspect_frame_visual(img_1080p, source=_source("c3"), cancel_token=cancelled)

    # Warm up and measure single-frame 1080p latency
    _ = inspect_frame_visual(
        img_1080p,
        source=_source("warmup"),
        proposed_redaction_boxes=(NormBBox(x1=0.02, y1=0.02, x2=0.10, y2=0.08),),
    )
    t0 = time.perf_counter()
    report = inspect_frame_visual(
        img_1080p,
        source=_source("lat"),
        proposed_redaction_boxes=(NormBBox(x1=0.02, y1=0.02, x2=0.10, y2=0.08),),
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert report.detector_unavailable is False
    assert any(f.category == MarkCategory.VIS_REPEAT for f in report.findings)
    assert elapsed_ms < 150.0, f"1080p inspect_frame_visual took {elapsed_ms:.1f}ms"


def test_dark_theme_multilingual_protected_and_shaded_table_precision() -> None:
    # Shaded table header + gray borders must NOT false-positive as VIS_REPEAT
    canvas = np.full((900, 1200, 3), 250, dtype=np.uint8)
    cv2.rectangle(canvas, (150, 150), (1050, 210), (230, 230, 230), -1)
    cv2.rectangle(canvas, (150, 150), (1050, 650), (170, 170, 170), 2)
    for r in range(1, 5):
        cv2.line(canvas, (150, 150 + r * 100), (1050, 150 + r * 100), (170, 170, 170), 2)
    shaded_table_img = Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))
    assert detect_repeated_visual_marks(shaded_table_img, source=_source("shaded_tbl")) == []

    # Dark theme document with subtle tiled marks + multilingual spaced protected OCR
    dark = np.full((900, 1200, 3), 28, dtype=np.uint8)
    cv2.putText(
        dark, "Dark Mode Spec", (120, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (225, 225, 225), 2
    )
    dark_img = _overlay_tiled_watermark(
        Image.fromarray(cv2.cvtColor(dark, cv2.COLOR_BGR2RGB)),
        alpha=0.25,
        tint=(110, 110, 140),
    )
    dark_hits = detect_repeated_visual_marks(dark_img, source=_source("dark_wm"))
    assert len(dark_hits) >= 3
    first = dark_hits[0].bbox_norm
    assert first is not None
    ja_hits = detect_repeated_visual_marks(
        dark_img,
        source=_source("ja_prot"),
        ocr_boxes=[OcrTextBox(text="社 外 秘", bbox_norm=first, confidence=0.92)],
    )
    assert any(
        f.category == MarkCategory.PROTECTED and f.policy_reason == ReasonCode.PROTECTED_MARK
        for f in ja_hits
    )


def test_logo_uri_fail_closed_multiscale_and_dynamic_vanish(tmp_path: Path) -> None:
    # Multi-scale logo: save 80x80 template, place 60x60 (0.75x) instance in top-left corner
    tmpl = np.full((80, 80, 3), 252, dtype=np.uint8)
    cv2.rectangle(tmpl, (12, 12), (68, 68), (20, 50, 190), 4)
    cv2.circle(tmpl, (40, 40), 16, (210, 80, 20), -1)
    tmpl_path = tmp_path / "badge.png"
    Image.fromarray(cv2.cvtColor(tmpl, cv2.COLOR_BGR2RGB)).save(tmpl_path)

    scene = np.full((900, 1200, 3), 252, dtype=np.uint8)
    scaled_badge = cv2.resize(tmpl, (60, 60), interpolation=cv2.INTER_AREA)
    scene[30:90, 40:100] = scaled_badge
    scene_img = Image.fromarray(cv2.cvtColor(scene, cv2.COLOR_BGR2RGB))

    cfg = VisualDetectionConfig(
        logo_template_paths=(
            str(tmpl_path),
            "https://untrusted.example/logo.png",
        )
    )
    findings = detect_logo_candidates(scene_img, source=_source("logo_ms"), config=cfg)
    assert any(f.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE for f in findings)
    assert any(
        f.detector_id == "privacy.visual.logo_template" and f.bbox_norm is not None
        for f in findings
    )

    # Disappeared finding on frame 1 -> VIS_DYNAMIC flagged
    s0 = SourceRef(job_id="j", source_id="s0", frame_id="f0")
    s1 = SourceRef(job_id="j", source_id="s1", frame_id="f1")
    f0 = [
        PrivacyFinding(
            finding_id="d0",
            source=s0,
            category=MarkCategory.VIS_LOGO,
            confidence=0.9,
            detector_id="privacy.visual.logo_template",
            detector_version="1.0",
            bbox_norm=NormBBox(x1=0.05, y1=0.05, x2=0.15, y2=0.15),
        )
    ]
    dyn = verify_dynamic_frame_identities([(s0, f0), (s1, ())])
    assert dyn.frame_identities_changed is True
    assert dyn.dynamic_frame_ids == ("f1",)
    assert any(f.category == MarkCategory.VIS_DYNAMIC for f in dyn.per_frame_findings["f1"])


def test_cropped_figure_secret_body_and_inspect_frame_content_loss(tmp_path: Path) -> None:
    crop_img = Image.new("RGB", (400, 300), (252, 252, 252))
    crop_bytes = strip_image_metadata(crop_img, image_format="PNG")
    res_secret = inspect_cropped_figure_z1(
        crop_bytes,
        frame_source=_source("fig_sec"),
        figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.5, y2=0.5),
        frame_size=(1000, 1000),
        ocr_provider=lambda _i: [
            OcrTextBox(
                text="token=sk-proj-abc1234567890XYZ_12345",
                bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.9, y2=0.2),
            )
        ],
    )
    assert res_secret.safe_to_emit is False
    assert ReasonCode.CREDENTIAL_DETECTED in res_secret.reason_codes

    # Missing template inside figure crop also fails closed
    res_unavail = inspect_cropped_figure_z1(
        crop_bytes,
        frame_source=_source("fig_unav"),
        figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.5, y2=0.5),
        frame_size=(1000, 1000),
        visual_config=VisualDetectionConfig(logo_template_paths=(str(tmp_path / "missing.png"),)),
    )
    assert res_unavail.safe_to_emit is False
    assert ReasonCode.DETECTOR_UNAVAILABLE in res_unavail.reason_codes

    # Singular 2x3 matrix & out-of-bounds crop_box_px rejected
    with pytest.raises(PrivacyValidationError):
        verify_transform_chain_consistency(
            (
                CoordinateTransformStep(
                    transform_id="sing_affine",
                    kind="enhance_deskew",
                    src_size=(400, 300),
                    dst_size=(400, 300),
                    matrix=(1.0, 2.0, 0.0, 2.0, 4.0, 0.0),
                ),
            )
        )
    with pytest.raises(PrivacyValidationError):
        verify_transform_chain_consistency(
            (
                CoordinateTransformStep(
                    transform_id="oob_px",
                    kind="roi_crop",
                    src_size=(400, 300),
                    dst_size=(400, 300),
                    params={"crop_box_px": [0.0, 0.0, 500.0, 300.0]},
                ),
            )
        )

    # inspect_frame_visual emits CONTENT_LOSS finding when body overlap exceeds threshold
    doc = _draw_clean_document()
    report = inspect_frame_visual(
        doc,
        source=_source("rep_loss"),
        proposed_redaction_boxes=(NormBBox(x1=0.10, y1=0.40, x2=0.90, y2=0.85),),
    )
    assert any(f.policy_reason == ReasonCode.CONTENT_LOSS for f in report.findings)
    assert report.body_retention_estimate < 0.75
