"""Unit tests for Phase 15 Track 1B semantic detector, transform chain, and Z1 sanitizer."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image, ImageOps

from video_scribe.ingest.dewarp import dewarp_document_image
from video_scribe.ingest.enhance import EnhanceMode, enhance_document_image
from video_scribe.privacy.metadata import verify_image_metadata_clean
from video_scribe.privacy.models import (
    ManualRedactionBox,
    PrivacyPolicyError,
    PrivacyValidationError,
    TextRedactionOp,
)
from video_scribe.privacy.sanitizer import (
    sanitize_frame_to_z1,
    sanitize_text,
    transform_bbox_chain,
    transform_bbox_step,
)
from video_scribe.privacy.semantic_detector import (
    CustomPrivacyDictionary,
    build_text_redactions,
    detect_text_findings,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    CoordinateTransformStep,
    MarkCategory,
    ReasonCode,
    SourceRef,
)


def _source(source_id: str = "src_san_01", frame_id: str = "f_001") -> SourceRef:
    return SourceRef(job_id="job_san_01", source_id=source_id, frame_id=frame_id)


def test_detect_credentials_100_percent_recall_and_no_plaintext_leak() -> None:
    secrets = [
        "sk-proj-abc1234567890XYZ_12345",
        "sk-ant-api03-secretkey987654321",
        "sk-fake-canary-00000000000000000000",
        "ghp_1234567890abcdefghijklmnopqr",
        "github_pat_11AAAAAA0123456789_abcdefg",
        "AKIAIOSFODNN7EXAMPLE",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        "postgres://admin:S3cr3tPass!@db.internal:5432/prod",
        "Bearer eyJTokenValue1234567890abcdef",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBALeaks\n-----END RSA PRIVATE KEY-----",
    ]
    doc = "\n".join(f"item_{i}: {s}" for i, s in enumerate(secrets))
    findings = detect_text_findings(doc, source=_source())
    ops = build_text_redactions(doc, findings)
    sanitized = sanitize_text(doc, ops)

    assert all(
        f.category == MarkCategory.SECRET_BODY and f.policy_reason == ReasonCode.CREDENTIAL_DETECTED
        for f in findings
    )
    serialized = " ".join(f.model_dump_json() for f in findings)
    for sec in secrets:
        assert sec not in sanitized
        assert sec not in serialized
    assert "[REDACTED_CREDENTIAL]" in sanitized


def test_detect_protected_marks_bilingual() -> None:
    text = (
        "Header: CONFIDENTIAL - TOP SECRET - INTERNAL ONLY - PROPRIETARY\n"
        "Footer: Copyright © 2026 Example Corp. All Rights Reserved. DRM Protected.\n"
        "中文密级：绝密 / 机密 / 内部机密 / 严禁外传 / 禁止外发 / 仅供内部 / 版权所有 / 受版权保护"
    )
    findings = detect_text_findings(text, source=_source())
    protected = [f for f in findings if f.category == MarkCategory.PROTECTED]
    assert len(protected) >= 15
    assert all(f.policy_reason == ReasonCode.PROTECTED_MARK for f in protected)


def test_detect_structured_pii_cn_id_checksum_and_dictionary() -> None:
    # ISO 7064 MOD 11-2 checksum: 190 % 11 == 3 -> check digit '9'
    valid_cn_id = "110105199003071239"
    invalid_cn_id = "110105199003071230"
    text = (
        "姓名：张三\n"
        "Owner: Alice Smith\n"
        "邮箱: CANARY_EMAIL_9941@corp.invalid\n"
        "手机: 13812345678, Intl: +1-415-555-0199\n"
        f"身份证: {valid_cn_id} 非校验数字: {invalid_cn_id}\n"
        "工号: CANARY_EMP_88120, 员工编号：E-2048, EMP-9001\n"
        "内网: https://wiki.corp.invalid/secret http://10.24.1.5:8080/admin\n"
        "公司: 星河智算科技 项目代号: PROJ-AURORA"
    )
    dictionary = CustomPrivacyDictionary(
        company_names=["星河智算科技"],
        project_codes=["PROJ-AURORA"],
    )
    findings = detect_text_findings(text, source=_source(), dictionary=dictionary)
    ops = build_text_redactions(text, findings)
    sanitized = sanitize_text(text, ops)

    assert "张三" not in sanitized
    assert "Alice Smith" not in sanitized
    assert "CANARY_EMAIL_9941@corp.invalid" not in sanitized
    assert "13812345678" not in sanitized
    assert "+1-415-555-0199" not in sanitized
    assert valid_cn_id not in sanitized
    assert invalid_cn_id in sanitized  # Checksum validation prevented false positive
    assert "CANARY_EMP_88120" not in sanitized
    assert "E-2048" not in sanitized
    assert "EMP-9001" not in sanitized
    assert "https://wiki.corp.invalid/secret" not in sanitized
    assert "10.24.1.5" not in sanitized
    assert "星河智算科技" not in sanitized
    assert "PROJ-AURORA" not in sanitized
    assert "[REDACTED_EMAIL]" in sanitized
    assert "[REDACTED_EMP_ID]" in sanitized
    assert "[REDACTED_ID]" in sanitized
    assert "[REDACTED_URL]" in sanitized
    assert "[REDACTED_PERSON]" in sanitized
    assert "[REDACTED_COMPANY]" in sanitized


def test_preserve_latex_markdown_table_and_code_identifiers() -> None:
    text = (
        "# Technical Section\n\n"
        "| metric_id | restricted_mode | value |\n"
        "| --- | --- | --- |\n"
        "| latency_p95 | false | 1234567890 |\n\n"
        "```python\n"
        "def compute_score(user_id: int) -> float:\n"
        "    return float(user_id) * 3.14159\n"
        "```\n\n"
        "$$E = mc^2 + \\frac{\\alpha}{\\beta}$$"
    )
    findings = detect_text_findings(text, source=_source())
    assert findings == []
    ops = build_text_redactions(text, findings)
    assert sanitize_text(text, ops) == text


def test_transform_bbox_chain_exif_all_orientations() -> None:
    # Verify transform_bbox_step matches PIL ImageOps.exif_transpose for all 8 orientations.
    for orient in range(1, 9):
        img = Image.new("RGB", (80, 40), (255, 255, 255))
        # Paint a 10x8 red block at [10..20, 4..12]
        for x in range(10, 20):
            for y in range(4, 12):
                img.putpixel((x, y), (255, 0, 0))
        exif = Image.Exif()
        exif[0x0112] = orient
        img.info["exif"] = exif.tobytes()
        transposed = ImageOps.exif_transpose(img)
        dw, dh = transposed.size

        src_box = NormBBox(x1=10 / 80, y1=4 / 40, x2=20 / 80, y2=12 / 40)
        step = CoordinateTransformStep(
            transform_id=f"exif_{orient}",
            kind="exif_rotate",
            src_size=(80, 40),
            dst_size=(dw, dh),
            params={"orientation": orient},
        )
        mapped = transform_bbox_step(src_box, step)
        assert mapped is not None

        red_xs = [
            x for x in range(dw) for y in range(dh) if transposed.getpixel((x, y)) == (255, 0, 0)
        ]
        red_ys = [
            y for x in range(dw) for y in range(dh) if transposed.getpixel((x, y)) == (255, 0, 0)
        ]
        actual_box = NormBBox(
            x1=min(red_xs) / dw,
            y1=min(red_ys) / dh,
            x2=(max(red_xs) + 1) / dw,
            y2=(max(red_ys) + 1) / dh,
        )
        assert mapped.x1 == pytest.approx(actual_box.x1, abs=1e-3)
        assert mapped.y1 == pytest.approx(actual_box.y1, abs=1e-3)
        assert mapped.x2 == pytest.approx(actual_box.x2, abs=1e-3)
        assert mapped.y2 == pytest.approx(actual_box.y2, abs=1e-3)


def test_transform_bbox_chain_homography_deskew_crop_resize() -> None:
    # Build tilted white sheet on dark desk with a known colored marker inside
    canvas = np.full((600, 800, 3), 25, dtype=np.uint8)
    src_quad = np.array([[140, 80], [660, 100], [700, 520], [100, 500]], dtype=np.int32)
    cv2.fillConvexPoly(canvas, src_quad, (240, 240, 240))
    # Draw dark text-like bars inside sheet so dewarp passes Gate 5
    for row in range(6):
        cv2.rectangle(canvas, (180, 140 + row * 45), (560, 155 + row * 45), (30, 30, 30), -1)
    # Paint bright blue marker at [260..320, 220..260]
    cv2.rectangle(canvas, (260, 220), (320, 260), (255, 0, 0), -1)

    dewarp_res = dewarp_document_image(canvas, mode="on")
    assert dewarp_res.applied
    assert dewarp_res.homography is not None and len(dewarp_res.homography) == 9

    dst_h, dst_w = dewarp_res.image.shape[:2]
    step_dewarp = CoordinateTransformStep(
        transform_id="tf_dewarp",
        kind="dewarp_homography",
        src_size=(800, 600),
        dst_size=(dst_w, dst_h),
        matrix=dewarp_res.homography,
    )
    step_crop = CoordinateTransformStep(
        transform_id="tf_crop",
        parent_transform_id="tf_dewarp",
        kind="roi_crop",
        src_size=(dst_w, dst_h),
        dst_size=(dst_w // 2, dst_h // 2),
        params={"crop_box_norm": [0.0, 0.0, 0.5, 0.5]},
    )
    step_resize = CoordinateTransformStep(
        transform_id="tf_resize",
        parent_transform_id="tf_crop",
        kind="resize",
        src_size=(dst_w // 2, dst_h // 2),
        dst_size=(640, 480),
    )

    marker_norm = NormBBox(x1=260 / 800, y1=220 / 600, x2=320 / 800, y2=260 / 600)
    mapped = transform_bbox_chain(marker_norm, (step_dewarp, step_crop, step_resize))
    assert mapped is not None

    # Verify the mapped box covers the blue marker pixels in dewarped->cropped space
    blue_mask = (
        (dewarp_res.image[:, :, 0] > 200)
        & (dewarp_res.image[:, :, 1] < 50)
        & (dewarp_res.image[:, :, 2] < 50)
    )
    ys, xs = np.where(blue_mask)
    assert len(xs) > 0
    actual_x_min = float(xs.min()) / dst_w
    actual_y_min = float(ys.min()) / dst_h
    # After 0.5 crop, normalized coord doubles
    assert mapped.x1 <= actual_x_min * 2.0 + 0.03
    assert mapped.y1 <= actual_y_min * 2.0 + 0.03

    # Out-of-crop box returns None
    outside = NormBBox(x1=0.80, y1=0.80, x2=0.90, y2=0.90)
    assert transform_bbox_step(outside, step_crop) is None

    # Deskew matrix check
    enh_res = enhance_document_image(canvas, mode=EnhanceMode.OFF)
    assert enh_res.deskew_matrix is None


def test_sanitize_frame_to_z1_end_to_end_and_protections(tmp_path: Path) -> None:
    # Build rotated photo with EXIF orientation 6 and sensitive red patch at raw [10..50, 10..30]
    img = Image.new("RGB", (200, 100), (245, 245, 245))
    for x in range(10, 50):
        for y in range(10, 30):
            img.putpixel((x, y), (220, 20, 20))
    exif = Image.Exif()
    exif[0x0112] = 6  # 90 deg CW
    exif[0x010F] = "LeakCamera"
    z0_path = tmp_path / "z0_frame.jpg"
    img.save(z0_path, format="JPEG", exif=exif.tobytes(), quality=95)
    z0_sha = hashlib.sha256(z0_path.read_bytes()).hexdigest()

    z1_dir = tmp_path / "z1"
    src = _source()
    manual = ManualRedactionBox(
        bbox_norm=NormBBox(x1=10 / 200, y1=10 / 100, x2=50 / 200, y2=30 / 100),
        category=MarkCategory.TEXT_ENTITY,
        frame_id="f_001",
    )

    artifact = sanitize_frame_to_z1(
        z0_path,
        z1_dir=z1_dir,
        source=src,
        policy_fingerprint="fp_test_001",
        image_format="PNG",
        enhance_mode=EnhanceMode.OFF,
        max_image_long_edge=100,
        manual_boxes=(manual,),
        fill_color=(0, 0, 0),
    )

    # Z0 untouched
    assert hashlib.sha256(z0_path.read_bytes()).hexdigest() == z0_sha
    # Z1 written atomically & verified clean
    assert artifact.output_path.exists()
    assert artifact.output_path.read_bytes() == artifact.frozen_bytes
    assert artifact.artifact_ref.sha256 == hashlib.sha256(artifact.frozen_bytes).hexdigest()
    assert artifact.artifact_ref.size_bytes == len(artifact.frozen_bytes)
    assert verify_image_metadata_clean(artifact.frozen_bytes) == []
    assert [step.kind for step in artifact.transform_chain] == ["exif_rotate", "resize"]
    assert len(artifact.artifact_ref.unreadable_regions) == 1

    # Verify the red sensitive patch was solidly masked to black in Z1
    with Image.open(io.BytesIO(artifact.frozen_bytes)) as z1_img:
        # rotated (100x200) -> resized max_long_edge=100 -> (50x100)
        assert z1_img.size == (50, 100)
        arr = np.asarray(z1_img)
        # Zero bright-red pixels remain
        red_pixels = np.sum((arr[:, :, 0] > 180) & (arr[:, :, 1] < 60) & (arr[:, :, 2] < 60))
        assert int(red_pixels) == 0

    # Hard reject PROTECTED / SECRET_BODY masking attempts
    with pytest.raises(ValueError):
        ManualRedactionBox(
            bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.2, y2=0.2),
            category=MarkCategory.PROTECTED,
        )

    from video_scribe.schemas.privacy import PrivacyFinding

    prot_finding = PrivacyFinding(
        finding_id="f_prot",
        source=src,
        category=MarkCategory.PROTECTED,
        detector_id="test",
        detector_version="1.0",
        bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.2, y2=0.2),
        policy_reason=ReasonCode.PROTECTED_MARK,
    )
    with pytest.raises(PrivacyPolicyError):
        sanitize_frame_to_z1(
            z0_path,
            z1_dir=z1_dir,
            source=src,
            policy_fingerprint="fp_test_001",
            findings=(prot_finding,),
        )


def test_sanitize_text_rejects_overlapping_ops() -> None:
    ops = [
        TextRedactionOp(start=0, end=5, category=MarkCategory.TEXT_ENTITY, replacement="[A]"),
        TextRedactionOp(start=3, end=8, category=MarkCategory.TEXT_ENTITY, replacement="[B]"),
    ]
    with pytest.raises(PrivacyValidationError):
        json.dumps(sanitize_text("0123456789", ops))
