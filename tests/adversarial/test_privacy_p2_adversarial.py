"""Independent heterogeneous adversarial tests for Privacy Shield P2 (Track 2D).

These tests attack the frozen P2 contract from the outside: degraded visual
input, Unicode/OCR evasion, org-policy collisions, stale-Z1 TOCTOU flows, and
PR-009 non-fabrication guarantees. No production code is modified here.
"""

from __future__ import annotations

import base64
import io
import json
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import cv2
import httpx
import numpy as np
import pytest
from PIL import Image

from video_scribe.cancellation import CancelToken, JobCancelledError
from video_scribe.config import (
    CustomSemanticRuleConfig,
    PrivacyConfig,
    PrivacySemanticPolicyConfig,
    _custom_rule_collision_id,
    tighten_with_org_policy,
)
from video_scribe.export.markdown import render_markdown
from video_scribe.privacy.engine import load_verified_z1_artifacts
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PrivacyValidationError,
    VisualDetectionConfig,
    compute_manual_boxes_sha256,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.sanitizer import (
    OcrTextBox,
    verify_transform_chain_consistency,
)
from video_scribe.privacy.semantic_detector import detect_text_findings
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.privacy.visual_detector import (
    detect_logo_candidates,
    detect_repeated_visual_marks,
    inspect_cropped_figure_z1,
    inspect_frame_visual,
    verify_dynamic_frame_identities,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    NormBBox,
    PrivacyViewMetadata,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportOptions
from video_scribe.schemas.privacy import (
    ApprovalDispatchState,
    ApprovedDestination,
    ApprovedRequest,
    CoordinateTransformStep,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyJobState,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
    SourceRef,
    ValidationResult,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord
from video_scribe.state.store import JobStore
from video_scribe.stitching.aligner import align_overlap
from video_scribe.stitching.healer import heal_boundary
from video_scribe.stitching.pipeline import _apply_privacy_postprocessing
from video_scribe.web import WebStudioServer
from video_scribe.web.privacy_views import (
    approve_job_privacy,
    prepare_job_privacy,
    save_job_privacy_boxes,
)

JOB_ID = "job_p2_adversarial"
FRAME_IDS = ("kf_000001", "kf_000002")
EMPTY_SHA = compute_manual_boxes_sha256(())


# ---------------------------------------------------------------------------
# Synthetic document / watermark fixtures
# ---------------------------------------------------------------------------
def _source(source_id: str = "src_adv", frame_id: str = "f_001") -> SourceRef:
    return SourceRef(job_id=JOB_ID, source_id=source_id, frame_id=frame_id)


def _scan_text(
    validator: PrivacyValidator, text: str
) -> tuple[list[PrivacyDecision], list[ReasonCode]]:
    decisions: list[PrivacyDecision] = []
    reasons: list[ReasonCode] = []

    def require(decision: PrivacyDecision, *codes: ReasonCode) -> None:
        decisions.append(decision)
        reasons.extend(codes)

    validator._scan_text(text, (), require)
    return decisions, reasons


def _draw_clean_document(width: int = 1200, height: int = 900) -> Image.Image:
    canvas = np.full((height, width, 3), 252, dtype=np.uint8)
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
        cv2.putText(
            canvas, c1, (tx1 + 20, y_pos), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (20, 20, 20), 2
        )
        cv2.putText(
            canvas, c2, (445, y_pos), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (20, 20, 20), 2
        )
        cv2.putText(
            canvas, c3, (745, y_pos), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (20, 20, 20), 2
        )
    return Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))


def _draw_dense_page() -> Image.Image:
    """Realistic dense academic page: uneven grid table plus code-block rails."""
    canvas = np.full((900, 1200, 3), 250, dtype=np.uint8)
    cv2.putText(
        canvas,
        "Table 4: Latency budget across heterogeneous batches",
        (80, 70),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.8,
        (15, 15, 15),
        2,
        cv2.LINE_AA,
    )

    # Code block with a gutter rail, numbered lines, and uneven underlines.
    cv2.rectangle(canvas, (80, 110), (520, 470), (40, 40, 40), 2)
    cv2.line(canvas, (330, 110), (330, 470), (150, 150, 150), 2)
    y = 140
    for index in range(9):
        cv2.putText(
            canvas,
            f"{index + 1:02d}",
            (95, y),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            (90, 90, 90),
            1,
            cv2.LINE_AA,
        )
        cv2.putText(
            canvas,
            f"result_{index} = process(batch_{index})",
            (345, y),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            (25, 25, 25),
            1,
            cv2.LINE_AA,
        )
        if index in {2, 5}:
            cv2.line(canvas, (345, y + 8), (500, y + 8), (170, 170, 170), 1)
        y += 36

    # Dense table with deliberately uneven row heights and column positions.
    tx1, ty1, tx2, ty2 = 560, 120, 1140, 640
    cv2.rectangle(canvas, (tx1, ty1), (tx2, ty2), (30, 30, 30), 2)
    row_edges = [120, 168, 205, 268, 310, 377, 426, 505, 548, 640]
    for ry in row_edges[1:-1]:
        cv2.line(canvas, (tx1, ry), (tx2, ry), (95, 95, 95), 1)
    for cx in (690, 820, 955, 1070):
        cv2.line(canvas, (cx, ty1), (cx, ty2), (95, 95, 95), 1)
    cells = [
        "Batch",
        "Frames",
        "p95 ms",
        "Peak MB",
        "b_0001",
        "412",
        "38",
        "84",
        "b_0002",
        "377",
        "41",
        "79",
        "b_0003",
        "455",
        "44",
        "88",
        "b_0004",
        "390",
        "36",
        "81",
        "b_0005",
        "421",
        "39",
        "83",
    ]
    for index, value in enumerate(cells):
        row, col = divmod(index, 4)
        y_pos = row_edges[row] + 32
        cv2.putText(
            canvas,
            value,
            (tx1 + 14 + col * 130, y_pos),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (20, 20, 20),
            1,
            cv2.LINE_AA,
        )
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
) -> Image.Image:
    base = np.asarray(image.convert("RGB"), dtype=np.float32).copy()
    mask_tile = _make_diagonal_tile()[:, :, 0] > 40
    th, tw = mask_tile.shape
    positions = ((120, 130), (680, 130), (380, 410), (120, 680), (680, 680))
    for px, py in positions:
        y2 = min(base.shape[0], py + th)
        x2 = min(base.shape[1], px + tw)
        sub_mask = mask_tile[: y2 - py, : x2 - px]
        for ch in range(3):
            region = base[py:y2, px:x2, ch]
            region[sub_mask] = (1.0 - alpha) * region[sub_mask] + alpha * float(tint[ch])
    return Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))


def _finding(
    finding_id: str,
    frame_id: str,
    category: MarkCategory,
    bbox: tuple[float, float, float, float],
    detector_id: str = "adversarial.detector",
) -> PrivacyFinding:
    return PrivacyFinding(
        finding_id=finding_id,
        source=_source(f"src_{finding_id}", frame_id),
        category=category,
        confidence=0.95,
        detector_id=detector_id,
        detector_version="1.0.0",
        bbox_norm=NormBBox(x1=bbox[0], y1=bbox[1], x2=bbox[2], y2=bbox[3]),
    )


# ---------------------------------------------------------------------------
# Group 1: Track 2A visual detector stress
# ---------------------------------------------------------------------------
def test_repeat_watermark_survives_low_light_noise_and_jpeg() -> None:
    base = _overlay_tiled_watermark(_draw_clean_document())
    arr = np.asarray(base, dtype=np.float32) * 0.5
    rng = np.random.default_rng(7)
    arr = np.clip(arr + rng.normal(0.0, 4.0, arr.shape), 0, 255).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=45)
    degraded = Image.open(io.BytesIO(buf.getvalue()))

    findings = detect_repeated_visual_marks(degraded, source=_source("wm_lowlight"))
    assert findings, "semi-transparent watermark lost under low-light/noise/JPEG"
    assert all(f.category == MarkCategory.VIS_REPEAT for f in findings)
    assert all(f.bbox_norm is not None for f in findings)


def test_repeat_watermark_survives_rotation_and_perspective() -> None:
    base = np.asarray(_overlay_tiled_watermark(_draw_clean_document()))
    bgr = cv2.cvtColor(base, cv2.COLOR_RGB2BGR)

    rot = cv2.getRotationMatrix2D((600.0, 450.0), 4.0, 1.0)
    rotated = cv2.warpAffine(bgr, rot, (1200, 900), borderValue=(250, 250, 250))

    src = np.float32([[0, 0], [1199, 0], [1199, 899], [0, 899]])
    dst = np.float32([[9, 6], [1190, 0], [1199, 893], [0, 899]])
    matrix = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(bgr, matrix, (1200, 900), borderValue=(250, 250, 250))

    for name, frame in (("rot", rotated), ("warp", warped)):
        image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        findings = detect_repeated_visual_marks(image, source=_source(f"wm_{name}"))
        assert findings, f"watermark lost after {name}"
        assert all(f.category == MarkCategory.VIS_REPEAT for f in findings)


def test_dense_clean_table_and_code_grid_do_not_false_positive() -> None:
    page = _draw_dense_page()
    findings = detect_repeated_visual_marks(page, source=_source("dense_clean"))
    assert findings == [], (
        "clean academic table/code grid falsely classified as a repeating watermark"
    )


def test_spaced_protected_ocr_text_upgrades_watermark_marks() -> None:
    watermarked = _overlay_tiled_watermark(_draw_clean_document())
    seed = detect_repeated_visual_marks(watermarked, source=_source("wm_protected"))
    assert seed
    first_box = seed[0].bbox_norm
    assert first_box is not None
    ocr_boxes = [
        OcrTextBox(
            text="C O N F I D E N T I A L",
            bbox_norm=first_box,
            confidence=0.93,
        )
    ]
    upgraded = detect_repeated_visual_marks(
        watermarked,
        source=_source("wm_protected_2"),
        ocr_boxes=ocr_boxes,
    )
    protected = [
        finding for finding in upgraded if finding.category == MarkCategory.PROTECTED
    ]
    assert protected, "protected-text watermark was not upgraded to PROTECTED"
    assert all(
        finding.policy_reason == ReasonCode.PROTECTED_MARK for finding in protected
    )


def test_adversarial_logo_templates_fail_closed(tmp_path: Path) -> None:
    missing = tmp_path / "missing_logo.png"
    corrupt = tmp_path / "corrupt_logo.png"
    corrupt.write_bytes(b"\x89PNG\r\n\x1a\nnot-really-a-png")
    config = VisualDetectionConfig(
        logo_template_paths=(
            str(missing),
            str(corrupt),
            "https://evil.invalid/logo.png",
            r"\\evil\share\logo.png",
        )
    )
    findings = detect_logo_candidates(
        _draw_clean_document(), source=_source("logo_fail"), config=config
    )
    unavailable = [
        finding
        for finding in findings
        if finding.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE
    ]
    assert len(unavailable) == 4
    assert all(finding.bbox_norm is None for finding in unavailable)
    assert all(finding.confidence == 0.0 for finding in unavailable)
    assert all(finding.category == MarkCategory.VIS_LOGO for finding in unavailable)

    for bad_path in ("https://evil.invalid/logo.png", r"\\evil\share\logo.png"):
        with pytest.raises(ValueError):
            PrivacySemanticPolicyConfig(logo_template_paths=[bad_path])


def test_central_colorful_chart_is_not_a_corner_logo() -> None:
    canvas = np.full((900, 1200, 3), 255, dtype=np.uint8)
    cv2.rectangle(canvas, (120, 120), (1080, 760), (220, 220, 220), 2)
    bars = ((200, 300, (60, 90, 200)), (360, 180, (200, 80, 60)),
            (520, 420, (60, 170, 90)), (680, 240, (180, 60, 180)))
    for x, height, color in bars:
        cv2.rectangle(canvas, (x, 700 - height), (x + 100, 700), color, -1)
    chart = Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))
    findings = detect_logo_candidates(chart, source=_source("chart"))
    assert not [
        finding
        for finding in findings
        if finding.detector_id == "privacy.visual.logo_emblem"
    ], "central bar chart misclassified as a corner logo emblem"


def test_dynamic_badge_moves_are_caught_per_frame() -> None:
    frame0 = _source("dyn", "f_000")
    frame1 = _source("dyn", "f_001")
    frame2 = _source("dyn", "f_002")
    badge_top_right = _finding(
        "badge_tr", "f_001", MarkCategory.TEXT_ENTITY, (0.82, 0.03, 0.97, 0.10)
    )
    badge_bottom_left = _finding(
        "badge_bl", "f_002", MarkCategory.TEXT_ENTITY, (0.02, 0.88, 0.17, 0.95)
    )
    result = verify_dynamic_frame_identities(
        [(frame0, ()), (frame1, (badge_top_right,)), (frame2, (badge_bottom_left,))]
    )
    assert result.frame_identities_changed is True
    assert result.dynamic_frame_ids == ("f_001", "f_002")
    for frame_id in ("f_001", "f_002"):
        dynamic = [
            finding
            for finding in result.per_frame_findings[frame_id]
            if finding.category == MarkCategory.VIS_DYNAMIC
        ]
        assert dynamic, f"frame {frame_id} badge move not flagged"


def test_transform_chain_rejects_nonfinite_singular_and_out_of_bounds() -> None:
    def step(**kwargs: object) -> CoordinateTransformStep:
        return CoordinateTransformStep(**kwargs)  # type: ignore[arg-type]

    def forged_step(matrix: tuple[float, ...]) -> CoordinateTransformStep:
        base = step(
            transform_id="forged",
            kind="dewarp_homography",
            src_size=(800, 600),
            dst_size=(800, 600),
        )
        return base.model_copy(update={"matrix": matrix})

    nan_matrix = (float("nan"), 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    inf_matrix = (1.0, 0.0, 0.0, 0.0, float("inf"), 0.0, 0.0, 0.0, 1.0)
    assert not np.isfinite(np.asarray(nan_matrix)).all()
    singular_h = (1.0, 0.0, 0.0, 2.0, 0.0, 0.0, 0.0, 0.0, 1.0)
    cases = [
        (forged_step(nan_matrix),),
        (forged_step(inf_matrix),),
        (
            step(
                transform_id="singular",
                kind="dewarp_homography",
                src_size=(800, 600),
                dst_size=(800, 600),
                matrix=singular_h,
            ),
        ),
        (
            step(
                transform_id="size_a",
                kind="resize",
                src_size=(800, 600),
                dst_size=(400, 300),
            ),
            step(
                transform_id="size_b",
                kind="resize",
                src_size=(399, 300),
                dst_size=(200, 150),
            ),
        ),
        (
            step(
                transform_id="crop_flip",
                kind="figure_crop",
                src_size=(800, 600),
                dst_size=(400, 300),
                params={"crop_box_norm": [0.6, 0.1, 0.4, 0.7]},
            ),
        ),
        (
            step(
                transform_id="crop_px",
                kind="roi_crop",
                src_size=(800, 600),
                dst_size=(400, 300),
                params={"crop_box_px": [-1, 0, 400, 300]},
            ),
        ),
    ]
    for chain in cases:
        with pytest.raises(PrivacyValidationError):
            verify_transform_chain_consistency(chain)


def test_crop_inspection_exif_protected_and_edge_tolerance() -> None:
    frame_size = (1000, 1000)
    figure_bbox = NormBBox(x1=0.50, y1=0.20, x2=0.90, y2=0.80)
    clean_crop = Image.new("RGB", (400, 600), (250, 250, 250))

    exif = Image.Exif()
    exif[0x010F] = "CameraModelSecret"
    exif_buf = io.BytesIO()
    clean_crop.save(exif_buf, format="JPEG", exif=exif.tobytes())
    exif_res = inspect_cropped_figure_z1(
        exif_buf.getvalue(),
        frame_source=_source("fig_exif"),
        figure_bbox=figure_bbox,
        frame_size=frame_size,
    )
    assert exif_res.safe_to_emit is False
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in exif_res.reason_codes

    png_crop = io.BytesIO()
    clean_crop.save(png_crop, format="PNG")
    protected_res = inspect_cropped_figure_z1(
        png_crop.getvalue(),
        frame_source=_source("fig_protected"),
        figure_bbox=figure_bbox,
        frame_size=frame_size,
        ocr_provider=lambda _image: [
            OcrTextBox(
                text="C O N F I D E N T I A L",
                bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.8, y2=0.2),
                confidence=0.92,
            )
        ],
    )
    assert protected_res.safe_to_emit is False
    assert ReasonCode.PROTECTED_MARK in protected_res.reason_codes

    touching = inspect_cropped_figure_z1(
        png_crop.getvalue(),
        frame_source=_source("fig_touch"),
        figure_bbox=figure_bbox,
        frame_size=frame_size,
        frame_unreadable_regions=(
            NormBBox(x1=0.10, y1=0.20, x2=0.50, y2=0.80),
            NormBBox(x1=0.10, y1=0.20, x2=0.501, y2=0.80),
        ),
    )
    assert touching.redaction_uncertain is False
    assert touching.projected_unreadable_regions == ()

    overlap = inspect_cropped_figure_z1(
        png_crop.getvalue(),
        frame_source=_source("fig_overlap"),
        figure_bbox=figure_bbox,
        frame_size=frame_size,
        frame_unreadable_regions=(NormBBox(x1=0.45, y1=0.35, x2=0.65, y2=0.50),),
    )
    assert overlap.redaction_uncertain is True
    assert len(overlap.projected_unreadable_regions) == 1


def test_pre_cancelled_tokens_fail_immediately() -> None:
    token = CancelToken()
    token.cancel("cancelled", "adversarial stop")
    image = _draw_clean_document()
    crop_buf = io.BytesIO()
    Image.new("RGB", (100, 100), (250, 250, 250)).save(crop_buf, format="PNG")

    with pytest.raises(JobCancelledError):
        detect_repeated_visual_marks(image, source=_source("cancel"), cancel_token=token)
    with pytest.raises(JobCancelledError):
        detect_logo_candidates(image, source=_source("cancel"), cancel_token=token)
    with pytest.raises(JobCancelledError):
        inspect_frame_visual(image, source=_source("cancel"), cancel_token=token)
    with pytest.raises(JobCancelledError):
        inspect_cropped_figure_z1(
            crop_buf.getvalue(),
            frame_source=_source("cancel"),
            figure_bbox=NormBBox(x1=0.0, y1=0.0, x2=1.0, y2=1.0),
            frame_size=(100, 100),
            cancel_token=token,
        )


# ---------------------------------------------------------------------------
# Group 2: multilingual evasion, ReDoS, org-policy collisions
# ---------------------------------------------------------------------------
def test_unicode_and_spacing_evasion_caught_in_seven_languages() -> None:
    cases = {
        "zh": ("机 密", "机\u200b密"),
        "en": (
            "ＣＯＮＦＩＤＥＮＴＩＡＬ",
            "C\u200bO\u200bN\u200bF\u200bI\u200bD\u200bE\u200bN\u200bT\u200bI\u200bA\u200bL",
        ),
        "ja": ("社 外 秘",),
        "ko": ("대 외 비",),
        "de": ("V E R T R A U L I C H",),
        "fr": ("C O N F I D E N T I E L",),
        "es": ("C O N F I D E N C I A L",),
    }
    semantic = PrivacySemanticPolicyConfig()
    validator = PrivacyValidator(
        PrivacyPolicyEngine(PrivacyConfig(enabled=True, require_authorization=False))
    )
    source = _source("evasion")
    for language, samples in cases.items():
        for text in samples:
            findings = detect_text_findings(
                text, source=source, semantic_policy=semantic
            )
            protected = [
                finding
                for finding in findings
                if finding.category == MarkCategory.PROTECTED
            ]
            assert protected, f"{language} evasion not detected: {text!r}"
            assert all(
                finding.text_span == (0, len(text)) for finding in protected
            ), f"{language} span not mapped to exact original bounds: {text!r}"

            decisions, reasons = _scan_text(validator, text)
            assert PrivacyDecision.BLOCK in decisions, (
                f"{language} validator did not block: {text!r}"
            )
            assert ReasonCode.PROTECTED_MARK in reasons


@pytest.mark.parametrize(
    "pattern",
    ["(a+)+", "(?:[a-z]+){2,}", "(?P<x>a+)+", "(a|aa)+", ".*.*", r"(\w+)\1"],
)
def test_redos_regex_injection_rejected(pattern: str) -> None:
    with pytest.raises(ValueError):
        CustomSemanticRuleConfig(
            rule_id="redos_rule",
            pattern=pattern,
            category=MarkCategory.VIS_TEXT,
        )


def test_org_locked_rule_collision_cannot_be_neutralized() -> None:
    org_rule = CustomSemanticRuleConfig(
        rule_id="acme_secret",
        pattern=r"ORG-SECRET-\d+",
        category=MarkCategory.VIS_TEXT,
        decision_floor="BLOCK",
        policy_reason=ReasonCode.PROTECTED_MARK,
    )
    locked = PrivacyConfig.strict_default().model_copy(
        update={"semantic": PrivacySemanticPolicyConfig(custom_rules=[org_rule])}
    )
    user_rule = CustomSemanticRuleConfig(
        rule_id="acme_secret",
        pattern="NEVER_MATCH_XYZ",
        category=MarkCategory.VIS_TEXT,
    )
    effective = PrivacyConfig(
        enabled=True,
        semantic=PrivacySemanticPolicyConfig(custom_rules=[user_rule]),
    )

    tightened = tighten_with_org_policy(effective, locked)
    rules = {rule.rule_id: rule for rule in tightened.semantic.custom_rules}
    assert "acme_secret" in rules
    assert rules["acme_secret"].pattern == r"ORG-SECRET-\d+"
    assert rules["acme_secret"].decision_floor == "BLOCK"

    collision_id = _custom_rule_collision_id("acme_secret", "NEVER_MATCH_XYZ")
    assert collision_id in rules
    assert len(collision_id) <= 64
    assert rules[collision_id].pattern == "NEVER_MATCH_XYZ"
    assert "NEVER_MATCH_XYZ" not in rules["acme_secret"].pattern

    # Re-serializing the tightened snapshot must round-trip validation.
    snapshot = tightened.model_dump(mode="json")
    PrivacyConfig.model_validate(snapshot)

    # The org rule still wins at decision time even though the user reused its id.
    findings = detect_text_findings(
        "ORG-SECRET-4242",
        source=_source("org_collision"),
        semantic_policy=tightened.semantic,
    )
    assert any(
        finding.detector_id == "privacy.semantic.org_rule.acme_secret"
        for finding in findings
    )
    evaluation = PrivacyPolicyEngine(tightened).evaluate_findings(
        findings, source_classification=SourceClassification.INTERNAL_AUTHORIZED
    )
    assert evaluation.decision == PrivacyDecision.BLOCK


def test_threshold_and_language_downgrades_are_tightened() -> None:
    effective = PrivacyConfig(
        enabled=True,
        semantic=PrivacySemanticPolicyConfig(
            enabled_languages=["en"],
            min_confidence_for_auto_redact=0.10,
            max_body_overlap_ratio=0.95,
            logo_template_paths=["C:/org/effective.png"],
        ),
    )
    locked = PrivacyConfig.strict_default()
    tightened = tighten_with_org_policy(effective, locked)

    assert tightened.mode == PrivacyMode.STRICT
    assert tightened.semantic.min_confidence_for_auto_redact == 0.75
    assert tightened.semantic.max_body_overlap_ratio == 0.25
    assert set(tightened.semantic.enabled_languages) == {
        "de",
        "en",
        "es",
        "fr",
        "ja",
        "ko",
        "zh",
    }
    assert tightened.checks.visual_repeat is True
    assert tightened.checks.visual_logo is True
    assert tightened.checks.visual_dynamic is True
    assert tightened.checks.multilingual_semantic is True
    assert tightened.checks.ocr_deep_scan is True
    assert "C:/org/effective.png" in tightened.semantic.logo_template_paths


def test_cross_box_ocr_splitting_is_fused_with_union_bbox() -> None:
    policy = PrivacySemanticPolicyConfig()
    context = SemanticDetectionContext(
        semantic_policy=policy, enabled_languages=tuple(policy.enabled_languages)
    )
    boxes = [
        OcrTextBox(
            text="alice@",
            bbox_norm=NormBBox(x1=0.10, y1=0.10, x2=0.20, y2=0.14),
            confidence=0.98,
        ),
        OcrTextBox(
            text="corp.invalid",
            bbox_norm=NormBBox(x1=0.19, y1=0.10, x2=0.55, y2=0.14),
            confidence=0.98,
        ),
        OcrTextBox(
            text="CONFI",
            bbox_norm=NormBBox(x1=0.10, y1=0.30, x2=0.22, y2=0.34),
            confidence=0.97,
        ),
        OcrTextBox(
            text="DENTIAL",
            bbox_norm=NormBBox(x1=0.21, y1=0.30, x2=0.40, y2=0.34),
            confidence=0.97,
        ),
    ]
    findings = CompositeSemanticDetector().detect_ocr_boxes(
        boxes, source=_source("ocr_fusion"), context=context
    )

    email = [
        finding
        for finding in findings
        if finding.category == MarkCategory.TEXT_ENTITY
        and finding.bbox_norm is not None
        and finding.bbox_norm.x2 == pytest.approx(0.55, abs=1e-6)
    ]
    assert email, "split email was not fused across OCR boxes"
    assert email[0].bbox_norm is not None
    assert email[0].bbox_norm.x1 == pytest.approx(0.10, abs=1e-6)

    protected = [
        finding
        for finding in findings
        if finding.category == MarkCategory.PROTECTED
        and finding.bbox_norm is not None
    ]
    assert protected, "split CONFIDENTIAL was not fused across OCR boxes"
    union = protected[0].bbox_norm
    assert union is not None
    assert union.x1 == pytest.approx(0.10, abs=1e-6)
    assert union.x2 == pytest.approx(0.40, abs=1e-6)


# ---------------------------------------------------------------------------
# Group 3: stale-Z1 TOCTOU and web review attack surface
# ---------------------------------------------------------------------------
@pytest.fixture
def isolated_org_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep adversarial tests independent of any machine-wide org lock file."""
    monkeypatch.setattr(
        "video_scribe.web.privacy_views.load_org_locked_policy", lambda: None
    )


def _policy_config() -> PrivacyConfig:
    return PrivacyConfig(
        enabled=True,
        require_authorization=False,
        approved_destinations=[
            ApprovedDestination(
                destination_id="dest_cloud",
                trust_class=DestinationTrustClass.APPROVED_CLOUD,
                scheme="https",
                host="api.example.com",
                allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
            )
        ],
    )


def _write_png(path: Path, color: tuple[int, int, int] = (200, 210, 220)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (96, 54), color=color).save(path)


def _seed_job(
    tmp_path: Path,
    *,
    fingerprint: str = "fp-current",
    snapshot: dict[str, object] | None = None,
) -> tuple[Path, JobStore]:
    work_root = tmp_path / "work"
    job_dir = work_root / JOB_ID
    store = JobStore(job_dir)
    for index, frame_id in enumerate(FRAME_IDS):
        frame_path = job_dir / "keyframes" / f"{frame_id}.png"
        _write_png(frame_path, color=(200 + index * 10, 210, 220))
        store.upsert_keyframe(
            KeyframeRecord(
                frame_id=frame_id,
                seq_index=index,
                timestamp_sec=float(index + 1),
                frame_index=(index + 1) * 30,
                image_path=str(frame_path),
                width=96,
                height=54,
                sharpness=100.0,
                trigger_kind=FrameTriggerKind.INITIAL,
            )
        )
    store.upsert_privacy_job(
        JOB_ID,
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
        policy_snapshot=snapshot if snapshot is not None else {"mode": "strict"},
    )
    artifact_dir = job_dir / "privacy" / "candidates"
    for index, frame_id in enumerate(FRAME_IDS):
        artifact_path = artifact_dir / f"{frame_id}_z1.png"
        _write_png(artifact_path, color=(120, 130, 140))
        ref = SanitizedArtifactRef(
            artifact_id=f"art_{frame_id}",
            source_id=f"src_{index}",
            frame_id=frame_id,
            content_type="image/png",
            sha256="a" * 64,
            size_bytes=artifact_path.stat().st_size,
            policy_fingerprint=fingerprint,
            unreadable_regions=(NormBBox(x1=0.1, y1=0.1, x2=0.2, y2=0.2),),
        )
        store.save_privacy_artifact_ref(
            ref,
            job_id=JOB_ID,
            zone="Z1",
            rel_path=f"privacy/candidates/{frame_id}_z1.png",
            manual_boxes_sha256=EMPTY_SHA,
        )
    return work_root, store


def _approve(work_root: Path, config: PrivacyConfig) -> dict[str, object]:
    return approve_job_privacy(
        work_root,
        JOB_ID,
        grantor_role="owner",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        allowed_categories=[MarkCategory.VIS_TEXT],
        allowed_purposes=["recognize_batch"],
        allowed_destination_ids=["dest_cloud"],
        privacy_config=config,
    )


def test_boxes_change_revokes_z1_authorizations_and_approvals(
    tmp_path: Path, isolated_org_policy: None
) -> None:
    config = _policy_config()
    engine = PrivacyPolicyEngine(config)
    work_root, store = _seed_job(
        tmp_path,
        fingerprint=engine.policy_fingerprint,
        snapshot=config.model_dump(mode="json"),
    )

    approved = _approve(work_root, config)
    authorization = approved["authorization"]
    assert isinstance(authorization, dict)
    authorization_id = str(authorization["authorization_id"])

    now = datetime.now(UTC)
    store.save_privacy_validation(
        ValidationResult(
            validation_id="val_adv",
            decision=PrivacyDecision.ALLOW,
            policy_fingerprint=engine.policy_fingerprint,
            request_sha256="e" * 64,
            reason_codes=(),
            validator_version="adversarial/1",
            checked_at_utc=now.isoformat(),
        ),
        job_id=JOB_ID,
    )
    store.save_privacy_approval(
        ApprovedRequest(
            approval_id="appr_adv",
            job_id=JOB_ID,
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            destination_id="dest_cloud",
            model_id="model-x",
            request_sha256="e" * 64,
            policy_fingerprint=engine.policy_fingerprint,
            authorization_id=authorization_id,
            validation_id="val_adv",
            dispatch_state=ApprovalDispatchState.ISSUED,
            issued_at_utc=now.isoformat(),
            expires_at_utc=(now + timedelta(hours=1)).isoformat(),
            mac_hex="d" * 64,
        )
    )

    payload = save_job_privacy_boxes(
        work_root,
        JOB_ID,
        manual_boxes=[
            {
                "bbox_norm": [0.1, 0.1, 0.3, 0.3],
                "category": "VIS_TEXT",
                "frame_id": FRAME_IDS[0],
            }
        ],
    )
    assert payload["stale_z1"] is True
    assert payload["boxes_changed"] is True

    assert store.list_privacy_artifact_refs(JOB_ID) == []
    revoked = store.load_privacy_authorization(authorization_id)
    assert revoked is not None
    assert revoked.revoked_at_utc
    approval = store.load_privacy_approval("appr_adv")
    assert approval is not None
    assert approval.dispatch_state == ApprovalDispatchState.REVOKED

    with pytest.raises(ValueError, match="sanitized Z1 artifacts are stale"):
        _approve(work_root, config)


class _CountingTransport(httpx.BaseTransport):
    def __init__(self) -> None:
        self.calls = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(200, json={"ok": True})


def test_pipeline_extract_after_boxes_change_makes_zero_egress(
    tmp_path: Path, isolated_org_policy: None
) -> None:
    config = _policy_config()
    engine = PrivacyPolicyEngine(config)
    work_root, store = _seed_job(
        tmp_path,
        fingerprint=engine.policy_fingerprint,
        snapshot=config.model_dump(mode="json"),
    )
    approved = _approve(work_root, config)
    authorization = approved["authorization"]
    assert isinstance(authorization, dict)
    authorization_id = str(authorization["authorization_id"])

    # Simulate the web POST /boxes step (the route delegates to this function).
    save_job_privacy_boxes(
        work_root,
        JOB_ID,
        manual_boxes=[
            {
                "bbox_norm": [0.2, 0.2, 0.5, 0.5],
                "category": "VIS_TEXT",
                "frame_id": FRAME_IDS[1],
            }
        ],
    )

    # Extract cannot reuse pre-change Z1 artifacts under either sha.
    for expected in (EMPTY_SHA, compute_manual_boxes_sha256(())):
        assert (
            load_verified_z1_artifacts(
                store,
                JOB_ID,
                policy_fingerprint=engine.policy_fingerprint,
                expected_manual_boxes_sha256=expected,
            )
            == {}
        )

    revoked = store.load_privacy_authorization(authorization_id)
    assert revoked is not None and revoked.revoked_at_utc

    payload = ImmutableOutboundPayload(
        method="POST",
        normalized_url="https://api.example.com/v1/chat",
        destination_id="dest_cloud",
        model_id="model-x",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        content_type="application/json",
        body_bytes=b"{}",
        job_id=JOB_ID,
    )
    validator = PrivacyValidator(engine)
    validation = validator.validate_candidate_request(
        payload,
        authorization=revoked,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert validation.decision == PrivacyDecision.BLOCK
    assert ReasonCode.AUTHORIZATION_REVOKED in validation.reason_codes

    transport = _CountingTransport()
    gateway = PrivacyGateway(
        store=store,
        policy_engine=engine,
        config=config,
        inner_transport=transport,
    )
    with pytest.raises(PrivacyValidationError):
        gateway.issue_approval(payload, validation, revoked)
    assert transport.calls == 0


def _http_post(
    url: str, *, headers: dict[str, str], body: bytes
) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10.0) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def test_boxes_route_rejects_malformed_input_as_http_400(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    headers = {"Content-Type": "application/json"}
    bad_bodies = [
        {"manual_boxes": [123]},
        {
            "manual_boxes": [
                {"bbox_norm": [0.1, 0.1, 0.2, 0.2], "category": "PROTECTED"}
            ]
        },
        {"manual_boxes": [{"bbox_norm": [0.1, 0.1, 0.2, 0.2]}] * 257},
        {
            "manual_boxes": [
                {"bbox_norm": [0.1, 0.1, 0.2, 0.2], "label": "x" * 121}
            ]
        },
        {
            "manual_boxes": [
                {
                    "bbox_norm": [0.1, 0.1, 0.2, 0.2],
                    "frame_id": "kf_999999",
                }
            ]
        },
        {"manual_boxes": {"bbox_norm": [0.1, 0.1, 0.2, 0.2]}},
    ]
    with WebStudioServer(work_root=work_root, output_root=tmp_path / "out") as server:
        url = f"{server.url}api/jobs/{JOB_ID}/privacy/boxes"
        request_headers = {**headers, "X-VS-Token": server.token}
        for body in bad_bodies:
            status, _headers, raw = _http_post(
                url, headers=request_headers, body=json.dumps(body).encode()
            )
            assert status == 400, f"malformed boxes produced HTTP {status}: {body!r}"
            payload = json.loads(raw)
            assert payload["ok"] is False

        good = {
            "manual_boxes": [
                {"bbox_norm": [0.1, 0.1, 0.3, 0.3], "frame_id": FRAME_IDS[0]}
            ]
        }
        status, _headers, raw = _http_post(
            url, headers=request_headers, body=json.dumps(good).encode()
        )
        assert status == 200
        body = json.loads(raw)
        assert body["boxes_changed"] is True


def test_web_policy_overrides_cannot_inject_logo_paths(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    for overrides in (
        {"semantic": {"logo_template_paths": ["C:/evil/logo.png"]}},
        {"logo_template_paths": ["C:/evil/logo.png"]},
    ):
        with pytest.raises(ValueError, match="logo_template_paths"):
            prepare_job_privacy(
                work_root,
                JOB_ID,
                policy_overrides=overrides,
                manual_boxes=[],
            )


def test_validator_neutral_notice_and_base64_image_parity() -> None:
    config = _policy_config()
    validator = PrivacyValidator(PrivacyPolicyEngine(config))

    decisions: list[PrivacyDecision] = []
    reasons: list[ReasonCode] = []

    def require(decision: PrivacyDecision, *codes: ReasonCode) -> None:
        decisions.append(decision)
        reasons.extend(codes)

    notice = (
        "REDACTION NOTICE [REDACTED] Portions of this block overlap a masked "
        "region; occluded content was not fabricated."
    )
    validator._scan_text(notice, (), require)
    assert decisions == []
    assert reasons == []

    png_buf = io.BytesIO()
    Image.new("RGB", (4, 4), (250, 250, 250)).save(png_buf, format="PNG")
    encoded = base64.b64encode(png_buf.getvalue()).decode("ascii")
    payload = ImmutableOutboundPayload(
        method="POST",
        normalized_url="https://api.example.com/v1/chat",
        destination_id="dest_cloud",
        model_id="model",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        content_type="application/json",
        body_bytes=json.dumps(
            {
                "image": {"data": f"data:image/png;base64,{encoded}"},
                "text": "neutral caption",
            }
        ).encode(),
    )
    result = validator.validate_candidate_request(
        payload, source_classification=SourceClassification.INTERNAL_AUTHORIZED
    )
    assert result.decision == PrivacyDecision.ALLOW


# ---------------------------------------------------------------------------
# Group 4: PR-009 non-fabrication and uncertainty preservation
# ---------------------------------------------------------------------------
def _block(
    block_id: str,
    *,
    text: str = "Paragraph",
    block_type: BlockType = BlockType.PARAGRAPH,
    truncated_top: bool = False,
    truncated_bottom: bool = False,
    redaction_uncertain: bool = False,
) -> DocumentBlock:
    kwargs: dict[str, object] = {}
    if block_type == BlockType.TABLE:
        kwargs["table_headers"] = ["Metric", "Value"]
        kwargs["table_rows"] = [["latency", "38 ms"], ["memory", "84 MB"]]
    return DocumentBlock(
        block_id=block_id,
        block_type=block_type,
        text=text,
        truncated_top=truncated_top,
        truncated_bottom=truncated_bottom,
        redaction_uncertain=redaction_uncertain,
        provenance=ProvenanceRef(
            frame_ids=["kf_000001"],
            timestamp_start=0.0,
            timestamp_end=1.0,
            batch_id="batch_0000",
        ),
        **kwargs,  # type: ignore[arg-type]
    )


def _view() -> PrivacyViewMetadata:
    return PrivacyViewMetadata(view_kind="sanitized", policy_fingerprint="fp-pr009")


def _postprocess(blocks: list[DocumentBlock]) -> PrivacyViewMetadata:
    result = _apply_privacy_postprocessing(
        blocks,
        job_id=JOB_ID,
        effective_source="src_pr009",
        assets_dir=None,
        sanitized=False,
        keyframes_by_id=None,
        frame_unreadable_regions=None,
        content_loss_frame_ids=None,
        semantic_policy=None,
        visual_config=None,
        warnings=[],
        privacy_view=_view(),
    )
    assert result is not None
    return result


def test_split_batches_keep_redaction_uncertainty_and_view_ids() -> None:
    # Aligner path: duplicated table across batches, right side uncertain.
    left_table = [_block("tbl_1", block_type=BlockType.TABLE, truncated_bottom=True)]
    right_table = [
        _block("tbl_2", block_type=BlockType.TABLE, redaction_uncertain=True)
    ]
    remaining, _decision, _ = align_overlap(
        left_table,
        right_table,
        left_batch_id="batch_0000",
        right_batch_id="batch_0001",
    )
    assert remaining == []
    assert left_table[0].redaction_uncertain is True
    view = _postprocess(left_table)
    assert view.unverified_block_ids == ("tbl_1",)

    # Healer path: paragraph split across the batch boundary.
    left_para = [_block("par_1", text="alpha beta", truncated_bottom=True)]
    right_para = [
        _block(
            "par_2",
            text="gamma delta",
            truncated_top=True,
            redaction_uncertain=True,
        )
    ]
    healed = heal_boundary(left_para, right_para)
    assert healed.healed is True
    assert healed.healed_block is not None
    assert healed.healed_block.redaction_uncertain is True
    healed_view = _postprocess([healed.healed_block])
    assert healed.healed_block.block_id in healed_view.unverified_block_ids

    doc = MergedDocument(
        job_id=JOB_ID,
        source_video="video.mp4",
        blocks=left_table,
        privacy_view=view,
    )
    assert doc.privacy_view is not None
    assert "tbl_1" in doc.privacy_view.unverified_block_ids


def test_markdown_uncertain_warning_preserves_gfm_structures() -> None:
    warning = (
        "> [!WARNING] [redaction_uncertain] Portions of this block overlap a masked "
        "region; occluded content was not fabricated. Verify against the local original."
    )
    doc = MergedDocument(
        job_id=JOB_ID,
        source_video="video.mp4",
        blocks=[
            _block("tbl_1", block_type=BlockType.TABLE, redaction_uncertain=True),
            _block(
                "code_1",
                block_type=BlockType.CODE,
                text="print('visible')",
                redaction_uncertain=True,
            ),
            _block(
                "eq_1",
                block_type=BlockType.EQUATION,
                text="E = mc^2",
                redaction_uncertain=True,
            ),
        ],
    )
    text, _ = render_markdown(doc, ExportOptions())
    assert text.count(warning) == 3
    assert "| Metric | Value |" in text
    assert "print('visible')" in text
    assert "E = mc^2" in text
