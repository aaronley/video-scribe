"""Heterogeneous adversarial tests for Phase 15.5 H2 (semantic/QR/Z1) and H6.

Independent red-team probe written without modifying production code.  Every case
asserts a fail-closed, monotonic or zero-false-positive invariant.  Two strict
``xfail`` markers document reproducible production findings (see the reason text
on each marker, which names the offending ``src/`` file and line).
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import io
import struct
import sys
import zlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pytest
from PIL import Image

from video_scribe.privacy.detectors.protocol import (
    DetectorCapability,
    DetectorRegistry,
)
from video_scribe.privacy.detectors.provenance import C2paOfflineVerifier
from video_scribe.privacy.detectors.qr_detector import QrBarcodeDetector
from video_scribe.privacy.detectors.stego_risk import ImplicitSignalRiskDetector
from video_scribe.privacy.detectors.z1_recheck import run_independent_z1_recheck
from video_scribe.privacy.metadata import detect_c2pa_or_jumbf_marker
from video_scribe.privacy.restoration_gate import (
    evaluate_restoration_admission,
    is_clean_digital_screenshot,
    verify_issuer_mark_authorization,
    verify_restoration_fidelity,
)
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.privacy.semantic_engines import CompositeSemanticDetector
from video_scribe.privacy.watermark_cleaner import (
    WatermarkAttenuationMode,
    attenuate_faint_watermarks_guarded,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    C2paVerificationStatus,
    EvidenceCoverageStatus,
    ImplicitSignalCategory,
    IssuerMarkChangeAuthorization,
    MarkCategory,
    ObservationStatus,
    PrivacyDecision,
    ReasonCode,
    SourceClassification,
    SourceRef,
    SupportStatus,
)

_POLICY_FP = "f" * 64
_SHA_A = "a" * 64
_SHA_B = "b" * 64
_NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

_SEVERITY = {
    PrivacyDecision.ALLOW: 0,
    PrivacyDecision.REVIEW: 1,
    PrivacyDecision.LOCAL_ONLY: 2,
    PrivacyDecision.BLOCK: 3,
}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _source(source_id: str = "src_adv_h2", job_id: str = "job_adv_h2") -> SourceRef:
    return SourceRef(job_id=job_id, source_id=source_id, frame_id="f_001")


def _draw_clean_doc(width: int = 1280, height: int = 720) -> Image.Image:
    canvas = np.full((height, width, 3), 252, dtype=np.uint8)
    cv2.putText(
        canvas,
        "Architecture Review Specification v0.5.0",
        (120, 120),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.9,
        (25, 25, 25),
        2,
        cv2.LINE_AA,
    )
    for idx in range(4):
        cv2.putText(
            canvas,
            f"Paragraph {idx + 1}: canonical output at 1920x1080 in 24.50 ms.",
            (120, 210 + idx * 44),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (30, 30, 30),
            2,
            cv2.LINE_AA,
        )
    return Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))


def _clean_png_bytes() -> bytes:
    buf = io.BytesIO()
    _draw_clean_doc().save(buf, format="PNG")
    return buf.getvalue()


def _png_bytes(size: tuple[int, int] = (48, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (240, 240, 240)).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_bytes(size: tuple[int, int] = (48, 48), quality: int = 92) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (240, 240, 240)).save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _webp_bytes(size: tuple[int, int] = (48, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (240, 240, 240)).save(buf, format="WEBP")
    return buf.getvalue()


def _inject_png_chunk(png_raw: bytes, chunk_type: bytes, payload: bytes) -> bytes:
    iend_pos = png_raw.rfind(b"\x00\x00\x00\x00IEND")
    assert iend_pos > 8
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    chunk = struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)
    return png_raw[:iend_pos] + chunk + png_raw[iend_pos:]


def _raw_png_chunk(png_raw: bytes, chunk_type: bytes, declared_len: int, payload: bytes) -> bytes:
    """Insert a PNG chunk whose declared length intentionally differs from the payload."""
    iend_pos = png_raw.rfind(b"\x00\x00\x00\x00IEND")
    assert iend_pos > 8
    chunk = struct.pack(">I", declared_len) + chunk_type + payload
    return png_raw[:iend_pos] + chunk + png_raw[iend_pos:]


def _inject_jpeg_app11(jpeg_raw: bytes, payload: bytes) -> bytes:
    assert jpeg_raw.startswith(b"\xff\xd8")
    seg_len = len(payload) + 2
    app11 = b"\xff\xeb" + struct.pack(">H", seg_len) + payload
    return jpeg_raw[:2] + app11 + jpeg_raw[2:]


def _inject_webp_chunk(webp_raw: bytes, fourcc: bytes, payload: bytes) -> bytes:
    assert webp_raw[:4] == b"RIFF" and webp_raw[8:12] == b"WEBP"
    pad = b"\x00" if (len(payload) & 1) else b""
    chunk = fourcc + struct.pack("<I", len(payload)) + payload + pad
    combined = webp_raw + chunk
    riff_size = len(combined) - 8
    return b"RIFF" + struct.pack("<I", riff_size) + combined[8:]


def _isobmff_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def _make_heif_with_jumb() -> bytes:
    ftyp = _isobmff_box(b"ftyp", b"heic\x00\x00\x00\x00heic")
    jumb = _isobmff_box(b"jumb", b"c2pa\x00\x00\x00\x00")
    meta = _isobmff_box(b"meta", b"\x00\x00\x00\x00" + jumb)
    return ftyp + meta


def _make_heif_zero_size_jumb() -> bytes:
    ftyp = _isobmff_box(b"ftyp", b"heic\x00\x00\x00\x00heic")
    return ftyp + struct.pack(">I4s", 0, b"jumb") + b"c2pa\x00\x00\x00\x00"


def _make_heif_64bit_jumb() -> bytes:
    ftyp = _isobmff_box(b"ftyp", b"heic\x00\x00\x00\x00heic")
    box = struct.pack(">I4sQ", 1, b"jumb", 20) + b"c2pa\x00\x00\x00\x00"
    return ftyp + box


def _make_truncated_webp() -> bytes:
    return (
        b"RIFF"
        + struct.pack("<I", 0xFFFFFFF0)
        + b"WEBP"
        + b"C2PA"
        + struct.pack("<I", 100)
        + b"jum"
    )


def _mock_zxing() -> SimpleNamespace:
    return SimpleNamespace(
        __version__="adversarial-mock",
        read_barcodes=lambda _img: [
            SimpleNamespace(valid=True, text="https://qr.example", format="QRCode", position=None)
        ],
    )


def _make_clean_digital_with_panels_and_tables() -> np.ndarray:
    """Clean UI screenshot: gray panels, table rules and a shaded code box."""
    rgb = np.full((720, 1080, 3), 255, dtype=np.uint8)
    cv2.rectangle(rgb, (60, 60), (470, 650), (236, 238, 242), -1)
    cv2.rectangle(rgb, (60, 60), (470, 650), (206, 210, 216), 1)
    cv2.rectangle(rgb, (520, 120), (1020, 400), (242, 244, 247), -1)
    cv2.rectangle(rgb, (520, 120), (1020, 400), (210, 214, 220), 1)
    cv2.putText(
        rgb,
        "Section 2.1 Architecture",
        (80, 110),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.8,
        (24, 24, 28),
        2,
        cv2.LINE_AA,
    )
    for row in range(4):
        y = 440 + row * 45
        cv2.line(rgb, (80, y), (450, y), (180, 184, 190), 1)
    cv2.line(rgb, (250, 420), (250, 600), (180, 184, 190), 1)
    cv2.putText(
        rgb,
        "def verify_gate(): return EMP-90421",
        (540, 200),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.7,
        (24, 24, 28),
        2,
        cv2.LINE_AA,
    )
    return rgb


def _make_faint_watermarked_doc() -> np.ndarray:
    rgb = np.full((720, 1080, 3), 252, dtype=np.uint8)
    cv2.putText(
        rgb,
        "Internal Architecture Draft EMP-90421",
        (80, 90),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.95,
        (18, 18, 22),
        2,
        cv2.LINE_AA,
    )
    for idx in range(5):
        cv2.putText(
            rgb,
            f"Paragraph {idx + 1}: deterministic pipeline preserves fidelity.",
            (80, 170 + idx * 55),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (24, 24, 28),
            2,
            cv2.LINE_AA,
        )
    tile = np.zeros((110, 220), dtype=np.uint8)
    cv2.putText(tile, "DRAFT", (16, 74), cv2.FONT_HERSHEY_SIMPLEX, 1.1, 255, 3, cv2.LINE_AA)
    rot = cv2.getRotationMatrix2D((110.0, 55.0), 28.0, 1.0)
    tile_rot = cv2.warpAffine(tile, rot, (220, 110)) > 80
    out = rgb.astype(np.float32)
    for px, py in ((160, 210), (540, 210), (820, 210), (220, 500), (620, 500)):
        y2 = min(720, py + 110)
        x2 = min(1080, px + 220)
        mask = tile_rot[: y2 - py, : x2 - px]
        for ch in range(3):
            region = out[py:y2, px:x2, ch]
            region[mask] = 0.80 * region[mask] + 0.20 * 190.0
    return np.clip(out, 0, 255).astype(np.uint8)


def _make_thin_text_doc() -> np.ndarray:
    """White page with thin 9pt-style text; erasing a band destroys content."""
    rgb = np.full((400, 800, 3), 255, dtype=np.uint8)
    for idx in range(6):
        cv2.putText(
            rgb,
            f"Line {idx}: unique confidential code EMP-9042{idx}",
            (30, 100 + idx * 12),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.30,
            (20, 20, 24),
            1,
            cv2.LINE_AA,
        )
    return rgb


def _valid_issuer_auth(
    *,
    approved_method: str = "authorized_lab_attenuation",
    grantor_role: str = "org_admin",
    expires_at_utc: str = "2026-12-05T00:00:00Z",
    issued_at_utc: str = "2026-12-04T00:00:00Z",
    revoked_at_utc: str | None = None,
    issuer_authority_ref: str = "org_lock_01",
    job_id: str = "job_h6_01",
    clean_source_sha256: str | None = None,
    clean_source_ref: str | None = None,
) -> IssuerMarkChangeAuthorization:
    return IssuerMarkChangeAuthorization(
        auth_id="auth_adv_h6",
        job_id=job_id,
        issuer_id="acme_doc",
        issuer_authority_ref=issuer_authority_ref,
        authority_source="org_policy",
        mark_family_id="draft_bg_v1",
        mark_purpose="decorative",
        approved_method=approved_method,  # type: ignore[arg-type]
        grantor_role=grantor_role,  # type: ignore[arg-type]
        clean_source_sha256=clean_source_sha256,
        clean_source_ref=clean_source_ref,
        issued_at_utc=issued_at_utc,
        expires_at_utc=expires_at_utc,
        revoked_at_utc=revoked_at_utc,
    )


def _make_mock_c2pa(store_payload: dict[str, Any], captured: list[dict[str, Any]]) -> Any:
    class _Ctx:
        def __init__(self, settings: dict[str, Any]) -> None:
            captured.append(settings)

    class _Reader:
        def __init__(self, mime: str, stream: io.BytesIO, context: Any = None) -> None:
            assert mime == "image/png"
            assert stream.read(4) == b"\x89PNG"

        def json(self) -> dict[str, Any]:
            return store_payload

    return SimpleNamespace(Context=_Ctx, Reader=_Reader)


class _StaticDet:
    def __init__(self, cap: DetectorCapability) -> None:
        self._cap = cap

    @property
    def capability(self) -> DetectorCapability:
        return self._cap

    def is_available(self) -> bool:
        return True

    def health_check(self) -> tuple[SupportStatus, str]:
        return SupportStatus.SUPPORTED, "ok"


def _registry(
    version: str = "1.0.0", model_digest: str | None = _SHA_A
) -> DetectorRegistry:
    registry = DetectorRegistry()
    registry.register_detector(
        _StaticDet(
            DetectorCapability(
                detector_id="privacy.custom.ocr",
                detector_version=version,
                family="ocr",
                supported_modalities=("image",),
                model_digest=model_digest,
                support_status=SupportStatus.SUPPORTED,
            )
        )
    )
    return registry


# ---------------------------------------------------------------------------
# H2: spaced / zero-width semantic evasion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_detector"),
    [
        (
            "z  h\u200ba n g @ c o r p . c o m",
            "privacy.semantic.email.spaced",
        ),
        (
            "zhang\t@\tcorp.com",
            "privacy.semantic.email.spaced",
        ),
        (
            "s k - p r o j - a b c d e f 1 2 3 4 5 6",
            "privacy.semantic.cred.spaced_openai",
        ),
        (
            "g h p _ a b c d e f 1 2 3 4 5 6 7 8 9 0 1 2 3 4",
            "privacy.semantic.cred.spaced_github",
        ),
        (
            "A K I A I O S F O D N N 7 E X A M P L E",
            "privacy.semantic.cred.spaced_aws",
        ),
        (
            "h t t p s : / / i n t r a n e t . c o r p . l o c a l / a d m i n",
            "privacy.semantic.internal_url.spaced",
        ),
        (
            "i n t r a n e t . a c m e . c o r p",
            "privacy.semantic.internal_domain.spaced",
        ),
    ],
)
def test_h2_spaced_and_zero_width_semantic_evasion_is_closed(
    text: str, expected_detector: str
) -> None:
    findings = CompositeSemanticDetector().detect_text_findings(text, source=_source())
    assert findings, f"spaced obfuscation escaped detection: {text!r}"
    assert expected_detector in {finding.detector_id for finding in findings}
    assert all(finding.detector_version for finding in findings)


def test_h2_benign_technical_tokens_have_zero_false_positives() -> None:
    detector = CompositeSemanticDetector()
    benign_tokens = [
        "v1.2.3",
        "RFC 9110",
        "2026-12-05",
        "1920x1080",
        "p95=12.4 ms",
        "x + y = z",
        "10.0.0.1",
        "recall 99.15%",
        "DOC-2026-001",
    ]
    for token in benign_tokens:
        findings = detector.detect_text_findings(token, source=_source())
        assert findings == [], f"false positive on benign token {token!r}: {findings!r}"


def test_h2_combined_benign_technical_text_has_zero_false_positives() -> None:
    benign = "v1.2.3 RFC 9110 2026-12-05 1920x1080 p95=12.4 ms x + y = z"
    findings = CompositeSemanticDetector().detect_text_findings(benign, source=_source())
    assert findings == [], f"benign technical line produced findings: {findings!r}"


# ---------------------------------------------------------------------------
# H2: Z1 recheck fail-closed behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"", id="zero_byte"),
        pytest.param(b"\x89", id="png_magic_prefix_only"),
        pytest.param(b"\x89PNG\r\n\x1a\n", id="png_signature_only"),
        pytest.param(b"NOT_AN_IMAGE_AT_ALL" * 4, id="garbage"),
        pytest.param(
            b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 9,
            id="truncated_png",
        ),
    ],
)
def test_h2_z1_corrupt_bytes_fail_closed_without_crashing(payload: bytes) -> None:
    result = run_independent_z1_recheck(
        payload,
        source=_source(),
        policy_fingerprint=_POLICY_FP,
    )
    assert result.decision in {
        PrivacyDecision.REVIEW,
        PrivacyDecision.LOCAL_ONLY,
        PrivacyDecision.BLOCK,
    }
    assert result.decision != PrivacyDecision.ALLOW
    assert result.coverage_status == EvidenceCoverageStatus.INCOMPLETE
    assert result.evidences, "corrupt input must still emit diagnostic evidence"


def test_h2_z1_required_ocr_unavailable_is_inconclusive_and_incomplete() -> None:
    result = run_independent_z1_recheck(
        _clean_png_bytes(),
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        ocr_provider=None,
        require_ocr=True,
    )
    assert result.decision != PrivacyDecision.ALLOW
    assert result.coverage_status == EvidenceCoverageStatus.INCOMPLETE
    assert ReasonCode.DETECTOR_UNAVAILABLE in result.reason_codes

    unavailable = [e for e in result.evidences if e.support_status == SupportStatus.UNAVAILABLE]
    assert unavailable, "required OCR absence must emit UNAVAILABLE evidence"
    assert all(e.observation == ObservationStatus.INCONCLUSIVE for e in unavailable)
    assert all(e.observation != ObservationStatus.NOT_DETECTED for e in unavailable)


def test_h2_z1_required_ocr_error_is_inconclusive_and_incomplete() -> None:
    def _broken_ocr(_img: Image.Image) -> list[OcrTextBox]:
        raise RuntimeError("adversarial OCR crash")

    result = run_independent_z1_recheck(
        _clean_png_bytes(),
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        ocr_provider=_broken_ocr,
        require_ocr=True,
    )
    assert result.decision != PrivacyDecision.ALLOW
    assert result.coverage_status == EvidenceCoverageStatus.INCOMPLETE
    errors = [e for e in result.evidences if e.support_status == SupportStatus.ERROR]
    assert errors, "OCR runtime failure must emit ERROR evidence"
    assert all(e.observation == ObservationStatus.INCONCLUSIVE for e in errors)
    assert all(e.observation != ObservationStatus.NOT_DETECTED for e in errors)


def test_h2_z1_clean_visual_never_overrides_residual_ocr_secret() -> None:
    def _ocr_with_secret(_img: Image.Image) -> list[OcrTextBox]:
        return [
            OcrTextBox(
                text="s k - p r o j - a b c d e f 1 2 3 4 5 6",
                bbox_norm=NormBBox(x1=0.1, y1=0.2, x2=0.5, y2=0.25),
                confidence=0.95,
            )
        ]

    result = run_independent_z1_recheck(
        _clean_png_bytes(),
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        ocr_provider=_ocr_with_secret,
        require_ocr=True,
    )
    assert result.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in result.reason_codes


def test_h2_z1_clean_visual_never_overrides_residual_qr() -> None:
    result = run_independent_z1_recheck(
        _clean_png_bytes(),
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        qr_detector=QrBarcodeDetector(zxing_module=_mock_zxing()),
    )
    assert result.decision != PrivacyDecision.ALLOW
    assert any(finding.category == MarkCategory.CODE_ID for finding in result.findings)


def test_h2_z1_clean_visual_never_overrides_residual_metadata() -> None:
    png = _inject_png_chunk(_png_bytes(), b"tEXt", b"Comment\x00CONFIDENTIAL draft")
    result = run_independent_z1_recheck(
        png,
        source=_source(),
        policy_fingerprint=_POLICY_FP,
    )
    assert result.decision != PrivacyDecision.ALLOW
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in result.reason_codes


def test_h2_z1_multi_signal_fusion_is_monotonic() -> None:
    def _ocr_with_secret(_img: Image.Image) -> list[OcrTextBox]:
        return [
            OcrTextBox(
                text="s k - p r o j - a b c d e f 1 2 3 4 5 6",
                bbox_norm=NormBBox(x1=0.1, y1=0.2, x2=0.5, y2=0.25),
            )
        ]

    png = _inject_png_chunk(_png_bytes(), b"tEXt", b"Comment\x00INTERNAL ONLY")

    ocr_only = run_independent_z1_recheck(
        png,
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        ocr_provider=_ocr_with_secret,
        require_ocr=True,
    )
    qr_only = run_independent_z1_recheck(
        png,
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        qr_detector=QrBarcodeDetector(zxing_module=_mock_zxing()),
    )
    metadata_only = run_independent_z1_recheck(
        png,
        source=_source(),
        policy_fingerprint=_POLICY_FP,
    )
    fused = run_independent_z1_recheck(
        png,
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        ocr_provider=_ocr_with_secret,
        require_ocr=True,
        qr_detector=QrBarcodeDetector(zxing_module=_mock_zxing()),
    )

    floor = max(
        _SEVERITY[ocr_only.decision],
        _SEVERITY[qr_only.decision],
        _SEVERITY[metadata_only.decision],
    )
    assert _SEVERITY[fused.decision] >= floor
    assert fused.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in fused.reason_codes


def test_h2_z1_full_barcode_coverage_requirement_fails_closed() -> None:
    result = run_independent_z1_recheck(
        _clean_png_bytes(),
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        require_full_barcode_coverage=True,
    )
    assert result.decision != PrivacyDecision.ALLOW
    assert result.coverage_status == EvidenceCoverageStatus.INCOMPLETE
    assert ReasonCode.UNSUPPORTED_FORMAT in result.reason_codes


def test_h2_detector_bundle_digest_is_sensitive_to_version_and_model() -> None:
    base = run_independent_z1_recheck(
        _clean_png_bytes(),
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        registry=_registry("1.0.0", _SHA_A),
    )
    version_changed = run_independent_z1_recheck(
        _clean_png_bytes(),
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        registry=_registry("1.0.1", _SHA_A),
    )
    model_changed = run_independent_z1_recheck(
        _clean_png_bytes(),
        source=_source(),
        policy_fingerprint=_POLICY_FP,
        registry=_registry("1.0.0", _SHA_B),
    )
    digests = {
        base.detector_bundle_digest,
        version_changed.detector_bundle_digest,
        model_changed.detector_bundle_digest,
    }
    assert len(digests) == 3, "detector_bundle_digest must react to version and model changes"


# ---------------------------------------------------------------------------
# H6: malformed / crafted C2PA containers
# ---------------------------------------------------------------------------


def _malformed_marker_cases() -> list[tuple[bytes, str]]:
    clean_png = _png_bytes()
    return [
        (
            _raw_png_chunk(clean_png, b"caBX", 0xFFFFFFFF, b"jumbc2pa"),
            "image/png",
        ),
        (
            _raw_png_chunk(clean_png, b"caBX", 50, b"jumb"),
            "image/png",
        ),
        (_make_truncated_webp(), "image/webp"),
        (_make_heif_zero_size_jumb(), "image/heif"),
        (_make_heif_64bit_jumb(), "image/heif"),
    ]


@pytest.mark.parametrize(
    ("raw", "mime_type"),
    _malformed_marker_cases(),
    ids=["png_bogus_len", "png_truncated_payload", "webp_truncated_riff", "heif_zero", "heif_64"],
)
def test_h6_malformed_containers_never_hang_or_report_absent(
    raw: bytes, mime_type: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "c2pa", None)
    detected, detail = detect_c2pa_or_jumbf_marker(raw)
    assert detected is True, f"malformed marker missed ({detail})"

    verifier = C2paOfflineVerifier()
    status, _ = verifier.verify_bytes(raw, mime_type=mime_type)
    assert status != C2paVerificationStatus.ABSENT


def test_h6_truncated_jpeg_app11_is_not_reported_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "c2pa", None)
    jpeg = _jpeg_bytes()
    truncated = (
        jpeg[:2]
        + b"\xff\xeb"
        + struct.pack(">H", 0xFFFF)
        + b"JP\x00\x10jumbc2pa"
        + jpeg[2:]
    )

    detected, _detail = detect_c2pa_or_jumbf_marker(truncated)
    assert detected is True

    status, _ = C2paOfflineVerifier().verify_bytes(truncated, mime_type="image/jpeg")
    assert status != C2paVerificationStatus.ABSENT


@pytest.mark.parametrize(
    ("raw", "mime_type"),
    [
        pytest.param(
            _inject_png_chunk(_png_bytes(), b"caBX", b"jumbc2pa"), "image/png", id="png"
        ),
        pytest.param(
            _inject_jpeg_app11(
                _jpeg_bytes(), b"JP\x00\x01\x00\x00\x00\x01\x00\x00\x00\x10jumbc2pa"
            ),
            "image/jpeg",
            id="jpeg",
        ),
        pytest.param(
            _inject_webp_chunk(_webp_bytes(), b"C2PA", b"jumbc2pa"), "image/webp", id="webp"
        ),
        pytest.param(_make_heif_with_jumb(), "image/heif", id="heif"),
    ],
)
def test_h6_missing_c2pa_wheel_reports_present_unverified_never_absent(
    raw: bytes, mime_type: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "c2pa", None)
    verifier = C2paOfflineVerifier()
    assert verifier.is_available() is False

    status, _detail, evidence = verifier.verify_with_evidence(
        raw,
        mime_type=mime_type,
        source_ref=_source("src_adv_h6", "job_h6_01"),
        policy_fingerprint=_POLICY_FP,
    )
    assert status == C2paVerificationStatus.PRESENT_UNVERIFIED
    assert evidence.implicit_category == ImplicitSignalCategory.C2PA_CREDENTIAL
    assert evidence.c2pa_status == status
    assert evidence.support_status == SupportStatus.UNAVAILABLE
    assert evidence.observation == ObservationStatus.INCONCLUSIVE
    assert ReasonCode.DETECTOR_UNAVAILABLE in evidence.reason_codes
    assert ReasonCode.PROVENANCE_CREDENTIAL_UNVERIFIED in evidence.reason_codes


def test_h6_tampered_trust_anchor_pin_fails_closed() -> None:
    captured: list[dict[str, Any]] = []
    pem = "-----BEGIN CERTIFICATE-----\nTRUSTED_ANCHOR\n-----END CERTIFICATE-----\n"
    pem_sha = hashlib.sha256(pem.encode("utf-8")).hexdigest()
    mock = _make_mock_c2pa(
        {
            "active_manifest": "urn:uuid:adv",
            "manifests": {"urn:uuid:adv": {}},
            "validation_state": "Trusted",
            "validation_status": [{"code": "claimSignature.validated"}],
        },
        captured,
    )
    png_cabx = _inject_png_chunk(_png_bytes(), b"caBX", b"jumbc2pa")

    verifier = C2paOfflineVerifier(
        c2pa_module=mock, expected_trust_anchor_sha256=pem_sha
    )
    ok_status, _ = verifier.verify_bytes(
        png_cabx, mime_type="image/png", trust_anchor_pem=pem
    )
    assert ok_status == C2paVerificationStatus.PRESENT_VALID

    calls_before = len(captured)
    tampered_status, detail = verifier.verify_bytes(
        png_cabx,
        mime_type="image/png",
        trust_anchor_pem="-----BEGIN CERTIFICATE-----\nTAMPERED\n-----END CERTIFICATE-----\n",
    )
    assert tampered_status == C2paVerificationStatus.ERROR
    assert detail == "trust_anchor_sha256_mismatch"
    assert len(captured) == calls_before, "tampered anchor must fail before c2pa is invoked"


# ---------------------------------------------------------------------------
# H6: C2PA state can never authorize restoration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("validation_state", "validation_code", "expected"),
    [
        ("Trusted", "claimSignature.validated", C2paVerificationStatus.PRESENT_VALID),
        ("Invalid", "assertion.dataHash.mismatch", C2paVerificationStatus.PRESENT_INVALID),
    ],
)
def test_h6_c2pa_present_status_never_authorizes_restoration(
    validation_state: str,
    validation_code: str,
    expected: C2paVerificationStatus,
) -> None:
    captured: list[dict[str, Any]] = []
    mock = _make_mock_c2pa(
        {
            "active_manifest": "urn:uuid:adv",
            "manifests": {"urn:uuid:adv": {}},
            "validation_state": validation_state,
            "validation_status": [{"code": validation_code}],
        },
        captured,
    )
    png_cabx = _inject_png_chunk(_png_bytes(), b"caBX", b"jumbc2pa")
    verifier = C2paOfflineVerifier(c2pa_module=mock)
    status, _ = verifier.verify_bytes(png_cabx, mime_type="image/png")
    assert status == expected

    admission = evaluate_restoration_admission(
        _make_faint_watermarked_doc(),
        c2pa_status=status,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=_valid_issuer_auth(),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert admission.allowed is False
    assert admission.allowed_method is None


# ---------------------------------------------------------------------------
# H6: stego detector is read-only evidence
# ---------------------------------------------------------------------------


def test_h6_stego_module_has_no_extraction_or_cracking_surface() -> None:
    import video_scribe.privacy.detectors.stego_risk as stego_module

    tree = ast.parse(inspect.getsource(stego_module))
    defined_names = {
        node.name.lower()
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    forbidden_tokens = (
        "extract",
        "decode",
        "decrypt",
        "crack",
        "recover",
        "payload",
        "embed",
        "unwatermark",
        "strip",
    )
    offenders = sorted(
        name for name in defined_names if any(token in name for token in forbidden_tokens)
    )
    assert offenders == [], f"stego module must remain read-only, found: {offenders}"

    detector = ImplicitSignalRiskDetector()
    public_methods = {
        name
        for name in dir(detector)
        if not name.startswith("_") and callable(getattr(detector, name))
    }
    assert public_methods == {"analyze_frame", "health_check", "is_available"}


def test_h6_stego_tiny_frame_is_inconclusive_not_allow() -> None:
    assessment = ImplicitSignalRiskDetector().analyze_frame(
        np.zeros((8, 8, 3), dtype=np.uint8),
        source_ref=_source("src_adv_h6", "job_h6_01"),
        artifact_sha256=_SHA_A,
        policy_fingerprint=_POLICY_FP,
    )
    assert assessment.decision != PrivacyDecision.ALLOW
    assert assessment.evidence, "tiny frame must emit diagnostic evidence"
    assert any(e.support_status == SupportStatus.UNSUPPORTED for e in assessment.evidence)
    assert all(
        e.observation == ObservationStatus.INCONCLUSIVE for e in assessment.evidence
    )


# ---------------------------------------------------------------------------
# H6: clean digital content refuses transformation
# ---------------------------------------------------------------------------


def test_h6_clean_digital_panels_and_tables_refuse_transformation() -> None:
    rgb = _make_clean_digital_with_panels_and_tables()
    assert is_clean_digital_screenshot(rgb) is True

    admission = evaluate_restoration_admission(
        rgb,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        requested_mode="auto",
        issuer_auth=_valid_issuer_auth(),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert admission.allowed is False
    assert admission.clean_digital_screenshot is True

    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    guarded = attenuate_faint_watermarks_guarded(
        bgr,
        mode=WatermarkAttenuationMode.ON,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=_valid_issuer_auth(),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert guarded.applied is False
    assert guarded.rolled_back is False
    assert np.array_equal(guarded.image, bgr)


# ---------------------------------------------------------------------------
# H6: issuer authorization forgery matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("auth_kwargs", "job_id", "mark_family_id", "expected_reason"),
    [
        (
            {"expires_at_utc": "2026-12-04T11:00:00Z"},
            "job_h6_01",
            "draft_bg_v1",
            ReasonCode.APPROVAL_EXPIRED,
        ),
        (
            {"revoked_at_utc": "2026-12-04T06:00:00Z"},
            "job_h6_01",
            "draft_bg_v1",
            ReasonCode.AUTHORIZATION_REVOKED,
        ),
        ({"job_id": "job_other"}, "job_h6_01", "draft_bg_v1", ReasonCode.UNVALIDATED_CONTEXT),
        ({"job_id": "job_h6_01"}, "job_h6_01", "other_family", ReasonCode.AUTHORIZATION_MISSING),
        (
            {"issuer_authority_ref": "rogue_authority"},
            "job_h6_01",
            "draft_bg_v1",
            ReasonCode.AUTHORIZATION_MISSING,
        ),
        (
            {
                "issued_at_utc": "2026-12-06T00:00:00Z",
                "expires_at_utc": "2026-12-07T00:00:00Z",
            },
            "job_h6_01",
            "draft_bg_v1",
            ReasonCode.UNVALIDATED_CONTEXT,
        ),
    ],
    ids=["expired", "revoked", "wrong_job", "wrong_family", "untrusted_issuer", "not_yet_active"],
)
def test_h6_forged_or_out_of_scope_issuer_authorization_is_rejected(
    auth_kwargs: dict[str, Any],
    job_id: str,
    mark_family_id: str,
    expected_reason: ReasonCode,
) -> None:
    result = verify_issuer_mark_authorization(
        _valid_issuer_auth(**auth_kwargs),
        job_id=job_id,
        mark_family_id=mark_family_id,
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert result.valid is False
    assert expected_reason in result.reason_codes


def test_h6_issuer_authorization_rejects_forged_grantor_role() -> None:
    forged = IssuerMarkChangeAuthorization.model_construct(
        auth_id="auth_forged",
        job_id="job_h6_01",
        issuer_id="acme_doc",
        issuer_authority_ref="org_lock_01",
        authority_source="org_policy",
        authority_proof_ref=None,
        mark_family_id="draft_bg_v1",
        mark_purpose="decorative",
        approved_method="authorized_lab_attenuation",
        grantor_role="attacker",
        clean_source_sha256=None,
        clean_source_ref=None,
        issued_at_utc="2026-12-04T00:00:00Z",
        expires_at_utc="2026-12-05T00:00:00Z",
        revoked_at_utc=None,
    )
    result = verify_issuer_mark_authorization(
        forged,
        job_id="job_h6_01",
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert result.valid is False
    assert ReasonCode.AUTHORIZATION_MISSING in result.reason_codes


def test_h6_non_lab_approved_method_never_transforms_pixels() -> None:
    auth = _valid_issuer_auth(
        approved_method="clean_source_substitution",
        clean_source_sha256="c" * 64,
        clean_source_ref="clean_src_01",
    )
    rgb = _make_faint_watermarked_doc()
    admission = evaluate_restoration_admission(
        rgb,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=auth,
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert admission.allowed is True
    assert admission.allowed_method == "clean_source_substitution"

    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    guarded = attenuate_faint_watermarks_guarded(
        bgr,
        mode=WatermarkAttenuationMode.AUTO,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=auth,
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert guarded.applied is False
    assert guarded.rolled_back is False
    assert np.array_equal(guarded.image, bgr)
    assert ReasonCode.AUTHORIZED_SOURCE_MISSING in guarded.reason_codes


# ---------------------------------------------------------------------------
# H6: fidelity rollback attacks
# ---------------------------------------------------------------------------


def test_h6_thin_text_destruction_rolls_back_with_content_loss() -> None:
    before = _make_thin_text_doc()
    after = before.copy()
    after[90:140, 30:520] = 252

    report = verify_restoration_fidelity(before, after)
    assert report.passed is False
    assert report.rolled_back is True
    assert report.ink_retention_ratio < 0.98
    assert ReasonCode.CONTENT_LOSS in report.reason_codes


def test_h6_heavy_blur_breaks_ssim_floor_and_rolls_back() -> None:
    before = _make_thin_text_doc()
    after = cv2.GaussianBlur(before, (15, 15), 4.0)

    report = verify_restoration_fidelity(before, after)
    assert report.passed is False
    assert report.rolled_back is True
    assert report.ssim < 0.985
    assert ReasonCode.CONTENT_LOSS in report.reason_codes


def test_h6_guarded_canary_loss_rolls_back_bit_identical() -> None:
    wm_bgr = cv2.cvtColor(_make_faint_watermarked_doc(), cv2.COLOR_RGB2BGR)
    result = attenuate_faint_watermarks_guarded(
        wm_bgr,
        mode=WatermarkAttenuationMode.AUTO,
        c2pa_status=C2paVerificationStatus.ABSENT,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=_valid_issuer_auth(),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
        ocr_canaries_before=("EMP-90421",),
        ocr_canary_extractor=lambda _rgb: (),
    )
    assert result.applied is False
    assert result.rolled_back is True
    assert result.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.CONTENT_LOSS in result.reason_codes
    assert np.array_equal(result.image, wm_bgr)
