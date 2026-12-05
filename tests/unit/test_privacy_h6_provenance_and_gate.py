"""Unit tests for Phase 15.5 H6: C2PA provenance, stego risk, 2-stage gate & rollback."""

from __future__ import annotations

import hashlib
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

from video_scribe.privacy.detectors.protocol import DetectorBackend, ProvenanceVerifier
from video_scribe.privacy.detectors.provenance import (
    C2paOfflineVerifier,
    policy_floor_for_c2pa_status,
)
from video_scribe.privacy.detectors.stego_risk import ImplicitSignalRiskDetector
from video_scribe.privacy.metadata import (
    detect_c2pa_or_jumbf_marker,
    sniff_image_container_format,
    strip_image_metadata,
    verify_image_metadata_clean,
)
from video_scribe.privacy.restoration_gate import (
    evaluate_restoration_admission,
    verify_issuer_mark_authorization,
    verify_restoration_fidelity,
)
from video_scribe.privacy.watermark_cleaner import (
    WatermarkAttenuationMode,
    attenuate_faint_watermarks_guarded,
)
from video_scribe.schemas.privacy import (
    C2paVerificationStatus,
    DetectionEvidence,
    ImplicitSignalCategory,
    IssuerMarkChangeAuthorization,
    ObservationStatus,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    SourceClassification,
    SourceRef,
    SupportStatus,
)

_POLICY_FP = "a" * 64
_NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)


def _source(source_id: str = "src_h6_01") -> SourceRef:
    return SourceRef(job_id="job_h6_01", source_id=source_id, frame_id="f_001")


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


def _make_clean_digital_with_code_box() -> np.ndarray:
    """Clean digital screenshot with light-gray shaded code box (242,244,247) & dark text."""
    rgb = np.full((720, 1080, 3), 255, dtype=np.uint8)
    # Shaded UI/code box spanning multiple 4x4 grid cells
    cv2.rectangle(rgb, (120, 180), (960, 560), (242, 244, 247), -1)
    cv2.rectangle(rgb, (120, 180), (960, 560), (210, 214, 220), 1)
    cv2.putText(
        rgb,
        "def verify_gate(): return EMP-90421",
        (150, 240),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.75,
        (24, 24, 28),
        2,
        cv2.LINE_AA,
    )
    cv2.putText(
        rgb,
        "Architecture Document Section 2.1",
        (120, 110),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.95,
        (20, 20, 24),
        2,
        cv2.LINE_AA,
    )
    return rgb


def _make_faint_watermarked_doc() -> np.ndarray:
    """Light document with dark text + tiled 28-deg faint diagonal watermark."""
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
            f"Paragraph {idx + 1}: deterministic streaming pipeline preserves fidelity.",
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


def _valid_issuer_auth(
    *,
    approved_method: str = "authorized_lab_attenuation",
    grantor_role: str = "org_admin",
    expires_at_utc: str = "2026-12-05T00:00:00Z",
    revoked_at_utc: str | None = None,
    issuer_authority_ref: str = "org_lock_01",
    job_id: str = "job_h6_01",
) -> IssuerMarkChangeAuthorization:
    return IssuerMarkChangeAuthorization(
        auth_id="auth_h6_01",
        job_id=job_id,
        issuer_id="acme_doc",
        issuer_authority_ref=issuer_authority_ref,
        authority_source="org_policy",
        mark_family_id="draft_bg_v1",
        mark_purpose="decorative",
        approved_method=approved_method,  # type: ignore[arg-type]
        grantor_role=grantor_role,  # type: ignore[arg-type]
        issued_at_utc="2026-12-04T00:00:00Z",
        expires_at_utc=expires_at_utc,
        revoked_at_utc=revoked_at_utc,
    )


# ---------------------------------------------------------------------------
# 1. C2PA / JUMBF container sniffer & offline verifier
# ---------------------------------------------------------------------------


def test_c2pa_sniffer_detects_all_four_containers_and_clean_absent() -> None:
    clean_png = _png_bytes()
    clean_jpg = _jpeg_bytes()
    clean_webp = _webp_bytes()

    assert sniff_image_container_format(clean_png) == "png"
    assert sniff_image_container_format(clean_jpg) == "jpeg"
    assert sniff_image_container_format(clean_webp) == "webp"

    assert detect_c2pa_or_jumbf_marker(clean_png) == (False, "no_c2pa_marker")
    assert detect_c2pa_or_jumbf_marker(clean_jpg) == (False, "no_c2pa_marker")
    assert detect_c2pa_or_jumbf_marker(clean_webp) == (False, "no_c2pa_marker")

    png_cabx = _inject_png_chunk(clean_png, b"caBX", b"jumb\x00\x00\x00\x00c2pa")
    assert detect_c2pa_or_jumbf_marker(png_cabx) == (True, "png_cabx_chunk")

    jpg_app11 = _inject_jpeg_app11(clean_jpg, b"JP\x00\x01\x00\x00\x00\x01\x00\x00\x00\x10jumbc2pa")
    assert detect_c2pa_or_jumbf_marker(jpg_app11) == (True, "jpeg_app11_jumbf")

    webp_c2pa = _inject_webp_chunk(clean_webp, b"C2PA", b"jumbc2pa")
    assert detect_c2pa_or_jumbf_marker(webp_c2pa) == (True, "webp_c2pa_chunk")

    heif_jumb = _make_heif_with_jumb()
    assert sniff_image_container_format(heif_jumb) == "isobmff"
    assert detect_c2pa_or_jumbf_marker(heif_jumb) == (True, "isobmff_jumb_box")

    # Existing metadata stripping & verify_image_metadata_clean remain intact
    with Image.open(io.BytesIO(clean_png)) as pil_img:
        stripped = strip_image_metadata(pil_img, image_format="PNG")
    assert verify_image_metadata_clean(stripped) == []


def test_c2pa_offline_verifier_when_c2pa_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "c2pa", None)
    verifier = C2paOfflineVerifier()
    assert isinstance(verifier, ProvenanceVerifier)
    assert verifier.is_available() is False
    assert verifier.capability.support_status == SupportStatus.UNAVAILABLE

    src = _source()
    png_cabx = _inject_png_chunk(_png_bytes(), b"caBX", b"jumbc2pa")
    status, _detail, ev = verifier.verify_with_evidence(
        png_cabx,
        mime_type="image/png",
        source_ref=src,
        policy_fingerprint=_POLICY_FP,
    )
    assert status == C2paVerificationStatus.PRESENT_UNVERIFIED
    assert ev.implicit_category == ImplicitSignalCategory.C2PA_CREDENTIAL
    assert ev.c2pa_status == C2paVerificationStatus.PRESENT_UNVERIFIED
    assert ev.support_status == SupportStatus.UNAVAILABLE
    assert ev.observation == ObservationStatus.INCONCLUSIVE
    assert ReasonCode.DETECTOR_UNAVAILABLE in ev.reason_codes
    assert ReasonCode.IMPLICIT_SIGNAL_INCONCLUSIVE in ev.reason_codes

    # Recognized clean container -> ABSENT (not UNAVAILABLE error)
    clean_status, _ = verifier.verify_bytes(_png_bytes(), mime_type="image/png")
    assert clean_status == C2paVerificationStatus.ABSENT

    # Unknown container -> UNSUPPORTED
    unk_status, _detail, unk_ev = verifier.verify_with_evidence(
        b"NOT_AN_IMAGE_CONTAINER_123456",
        mime_type="application/octet-stream",
        source_ref=src,
        policy_fingerprint=_POLICY_FP,
    )
    assert unk_status == C2paVerificationStatus.UNSUPPORTED
    assert unk_ev.support_status == SupportStatus.UNSUPPORTED
    assert ReasonCode.UNSUPPORTED_FORMAT in unk_ev.reason_codes


def test_c2pa_offline_verifier_with_mock_module_and_pinned_pem() -> None:
    captured_settings: list[dict[str, Any]] = []
    pem = "-----BEGIN CERTIFICATE-----\nTEST_ANCHOR\n-----END CERTIFICATE-----\n"
    pem_sha256 = hashlib.sha256(pem.encode("utf-8")).hexdigest()

    def _make_mock_c2pa(store_payload: dict[str, Any]) -> Any:
        class _Ctx:
            def __init__(self, settings: dict[str, Any]) -> None:
                captured_settings.append(settings)

        class _Reader:
            def __init__(self, mime: str, stream: io.BytesIO, context: Any = None) -> None:
                assert mime == "image/png"
                assert stream.read(4) == b"\x89PNG"

            def json(self) -> dict[str, Any]:
                return store_payload

        return SimpleNamespace(Context=_Ctx, Reader=_Reader)

    png_cabx = _inject_png_chunk(_png_bytes(), b"caBX", b"jumbc2pa")

    # 1) Trusted with matching PEM SHA-256 -> PRESENT_VALID + offline-only settings
    mock_valid = _make_mock_c2pa(
        {
            "active_manifest": "urn:uuid:1234",
            "manifests": {"urn:uuid:1234": {}},
            "validation_state": "Trusted",
            "validation_status": [{"code": "claimSignature.validated"}],
        }
    )
    verifier = C2paOfflineVerifier(
        c2pa_module=mock_valid,
        expected_trust_anchor_sha256=pem_sha256,
    )
    assert verifier.is_available() is True
    status, _ = verifier.verify_bytes(png_cabx, mime_type="image/png", trust_anchor_pem=pem)
    assert status == C2paVerificationStatus.PRESENT_VALID
    assert captured_settings[-1]["verify"]["remote_manifest_fetch"] is False
    assert captured_settings[-1]["verify"]["ocsp_fetch"] is False
    assert captured_settings[-1]["verify"]["verify_cert_anchors"] is True

    # Conservative policy floor never authorizes removal even when PRESENT_VALID
    floor_dec, floor_reasons = policy_floor_for_c2pa_status(status, privacy_mode=PrivacyMode.STRICT)
    assert floor_dec == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.PROTECTED_MARK in floor_reasons
    assert ReasonCode.IMPLICIT_SIGNAL_DETECTED in floor_reasons

    # 2) PEM trust anchor SHA-256 mismatch -> fail-closed ERROR before loading c2pa
    calls_before = len(captured_settings)
    bad_status, bad_detail = verifier.verify_bytes(
        png_cabx,
        mime_type="image/png",
        trust_anchor_pem="-----BEGIN CERTIFICATE-----\nTAMPERED\n-----END CERTIFICATE-----\n",
    )
    assert bad_status == C2paVerificationStatus.ERROR
    assert bad_detail == "trust_anchor_sha256_mismatch"
    assert len(captured_settings) == calls_before

    # 3) Invalid signature / hash mismatch -> PRESENT_INVALID
    mock_invalid = _make_mock_c2pa(
        {
            "active_manifest": "urn:uuid:1234",
            "manifests": {"urn:uuid:1234": {}},
            "validation_state": "Invalid",
            "validation_status": [{"code": "assertion.dataHash.mismatch"}],
        }
    )
    inv_verifier = C2paOfflineVerifier(c2pa_module=mock_invalid)
    inv_status, _ = inv_verifier.verify_bytes(png_cabx, mime_type="image/png")
    assert inv_status == C2paVerificationStatus.PRESENT_INVALID


# ---------------------------------------------------------------------------
# 2. Stego & implicit signal risk detector
# ---------------------------------------------------------------------------


def test_stego_detector_clean_vs_lsb_vs_microdot_vs_ordinary_defects() -> None:
    detector = ImplicitSignalRiskDetector()
    assert isinstance(detector, DetectorBackend)
    assert detector.capability.family == "stego"
    src = _source()

    # 1) Clean digital screenshot -> ALLOW + NOT_DETECTED
    clean_rgb = _make_clean_digital_with_code_box()
    clean_bgr = cv2.cvtColor(clean_rgb, cv2.COLOR_RGB2BGR)
    clean_res = detector.analyze_frame(
        clean_bgr,
        source_ref=src,
        artifact_sha256="1" * 64,
        policy_fingerprint=_POLICY_FP,
        privacy_mode=PrivacyMode.STRICT,
    )
    assert clean_res.decision == PrivacyDecision.ALLOW
    assert clean_res.category is None
    assert clean_res.evidence[0].observation == ObservationStatus.NOT_DETECTED

    # 2) Artificial random LSB injection on digital frame -> PUBLIC_STEG_CANDIDATE -> LOCAL_ONLY
    rng = np.random.default_rng(42)
    lsb_bgr = clean_bgr.copy()
    noise_bits = rng.integers(0, 2, size=lsb_bgr.shape[:2], dtype=np.uint8)
    lsb_bgr[:, :, 0] = (lsb_bgr[:, :, 0] & 0xFE) | noise_bits
    lsb_res = detector.analyze_frame(
        lsb_bgr,
        source_ref=src,
        artifact_sha256="2" * 64,
        policy_fingerprint=_POLICY_FP,
        privacy_mode=PrivacyMode.STRICT,
    )
    assert lsb_res.category == ImplicitSignalCategory.PUBLIC_STEG_CANDIDATE
    assert lsb_res.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.IMPLICIT_SIGNAL_DETECTED in lsb_res.reason_codes

    # 3) Periodic sparse yellow/luminance micro-dot tracing lattice -> BLOCK
    dot_bgr = clean_bgr.copy()
    for y in range(20, 700, 24):
        for x in range(20, 1060, 24):
            # Subtle blue-channel drop (yellow micro-dot) avoiding dark text
            if int(dot_bgr[y, x, 0]) > 200:
                dot_bgr[y, x, 0] = max(0, int(dot_bgr[y, x, 0]) - 28)
    dot_res = detector.analyze_frame(
        dot_bgr,
        source_ref=src,
        artifact_sha256="3" * 64,
        policy_fingerprint=_POLICY_FP,
        privacy_mode=PrivacyMode.STRICT,
    )
    assert dot_res.category == ImplicitSignalCategory.SUSPECTED_PROTECTED_OR_TRACING
    assert dot_res.decision == PrivacyDecision.BLOCK
    assert ReasonCode.PROTECTED_MARK in dot_res.reason_codes
    assert ReasonCode.IMPLICIT_SIGNAL_DETECTED in dot_res.reason_codes

    # 4) Ordinary JPEG compression artifacts -> non-blocking ALLOW
    grad = np.tile(np.linspace(180, 250, 512, dtype=np.uint8), (512, 1))
    grad_img = np.stack([grad, grad, grad], axis=-1)
    cv2.putText(grad_img, "Report", (40, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (20, 20, 20), 2)
    ok, enc = cv2.imencode(".jpg", grad_img, [cv2.IMWRITE_JPEG_QUALITY, 25])
    assert ok
    jpeg_bgr = cv2.imdecode(enc, cv2.IMREAD_COLOR)
    assert jpeg_bgr is not None
    jpeg_res = detector.analyze_frame(
        jpeg_bgr,
        source_ref=src,
        artifact_sha256="4" * 64,
        policy_fingerprint=_POLICY_FP,
        privacy_mode=PrivacyMode.STRICT,
    )
    assert jpeg_res.decision == PrivacyDecision.ALLOW
    assert jpeg_res.category in {
        ImplicitSignalCategory.COMPRESSION_ARTIFACT,
        ImplicitSignalCategory.ORDINARY_MOIRE_OR_LIGHTING,
        None,
    }


# ---------------------------------------------------------------------------
# 3. Stage-A restoration admission gate & FR-02 authorization
# ---------------------------------------------------------------------------


def test_restoration_admission_gate_blocks_false_triggers_c2pa_and_bad_auth() -> None:
    clean_rgb = _make_clean_digital_with_code_box()
    wm_rgb = _make_faint_watermarked_doc()

    # 1) Clean digital screenshot with shaded code box -> BLOCKED/NOT APPLIED (fixes H1 AUTO FP!)
    clean_dec = evaluate_restoration_admission(
        clean_rgb,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        requested_mode="auto",
        issuer_auth=_valid_issuer_auth(),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert clean_dec.clean_digital_screenshot is True
    assert clean_dec.allowed is False
    assert clean_dec.allowed_method is None

    # 2) C2PA present -> HARD BLOCKED even with valid org_admin auth
    c2pa_dec = evaluate_restoration_admission(
        wm_rgb,
        is_screen_photo=True,
        c2pa_status=C2paVerificationStatus.PRESENT_VALID,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=_valid_issuer_auth(),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert c2pa_dec.allowed is False
    assert ReasonCode.PROTECTED_MARK in c2pa_dec.reason_codes

    # 3) Expired / revoked / wrong-issuer / untrusted authority -> BLOCKED
    expired_check = verify_issuer_mark_authorization(
        _valid_issuer_auth(expires_at_utc="2026-12-04T11:00:00Z"),
        job_id="job_h6_01",
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert expired_check.valid is False
    assert ReasonCode.APPROVAL_EXPIRED in expired_check.reason_codes

    revoked_check = verify_issuer_mark_authorization(
        _valid_issuer_auth(revoked_at_utc="2026-12-04T06:00:00Z"),
        job_id="job_h6_01",
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert revoked_check.valid is False
    assert ReasonCode.AUTHORIZATION_REVOKED in revoked_check.reason_codes

    wrong_org = evaluate_restoration_admission(
        wm_rgb,
        c2pa_status=C2paVerificationStatus.ABSENT,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=_valid_issuer_auth(issuer_authority_ref="rogue_org"),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert wrong_org.allowed is False
    assert ReasonCode.AUTHORIZATION_MISSING in wrong_org.reason_codes

    # 4) Valid org_admin authorization on own decorative mark -> ALLOWED
    own_mark_ev = DetectionEvidence(
        evidence_id="ev_own_01",
        source_ref=_source(),
        artifact_sha256="5" * 64,
        detector_id="privacy.visual.repeat",
        detector_version="1.0.0",
        policy_fingerprint=_POLICY_FP,
        implicit_category=ImplicitSignalCategory.AUTHORIZED_OWN_DECORATIVE_MARK,
        support_status=SupportStatus.SUPPORTED,
        observation=ObservationStatus.DETECTED,
    )
    allowed_dec = evaluate_restoration_admission(
        wm_rgb,
        c2pa_status=C2paVerificationStatus.ABSENT,
        implicit_signals=(own_mark_ev,),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=_valid_issuer_auth(),
        job_id="job_h6_01",
        mark_family_id="draft_bg_v1",
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert allowed_dec.allowed is True
    assert allowed_dec.decision == PrivacyDecision.ALLOW
    assert allowed_dec.allowed_method == "authorized_lab_attenuation"


# ---------------------------------------------------------------------------
# 4. Stage-B fidelity rollback & guarded watermark cleaner
# ---------------------------------------------------------------------------


def test_verify_restoration_fidelity_and_guarded_rollback() -> None:
    clean_rgb = _make_clean_digital_with_code_box()
    blurred_rgb = cv2.GaussianBlur(clean_rgb, (15, 15), 4.0)

    blur_report = verify_restoration_fidelity(
        clean_rgb,
        blurred_rgb,
        ocr_canaries_before=("EMP-90421",),
        ocr_canaries_after=("EMP-90421",),
    )
    assert blur_report.passed is False
    assert blur_report.rolled_back is True
    assert ReasonCode.CONTENT_LOSS in blur_report.reason_codes

    canary_drop_report = verify_restoration_fidelity(
        clean_rgb,
        clean_rgb.copy(),
        ocr_canaries_before=("EMP-90421",),
        ocr_canaries_after=("unrelated text",),
    )
    assert canary_drop_report.passed is False
    assert canary_drop_report.rolled_back is True
    assert canary_drop_report.dropped_canaries == ("EMP-90421",)
    assert ReasonCode.CONTENT_LOSS in canary_drop_report.reason_codes

    # Guarded attenuation on clean digital screenshot with shaded code box -> NOT APPLIED
    clean_bgr = cv2.cvtColor(clean_rgb, cv2.COLOR_RGB2BGR)
    clean_guarded = attenuate_faint_watermarks_guarded(
        clean_bgr,
        mode=WatermarkAttenuationMode.AUTO,
        c2pa_status=C2paVerificationStatus.ABSENT,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=_valid_issuer_auth(),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
    )
    assert clean_guarded.applied is False
    assert clean_guarded.admission.clean_digital_screenshot is True
    assert np.array_equal(clean_guarded.image, clean_bgr)

    # Guarded attenuation on watermarked doc with valid auth -> APPLIED & high fidelity
    wm_bgr = cv2.cvtColor(_make_faint_watermarked_doc(), cv2.COLOR_RGB2BGR)
    ok_res = attenuate_faint_watermarks_guarded(
        wm_bgr,
        mode=WatermarkAttenuationMode.AUTO,
        c2pa_status=C2paVerificationStatus.ABSENT,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        issuer_auth=_valid_issuer_auth(),
        allowed_issuer_authority_refs=("org_lock_01",),
        now_utc=_NOW,
        ocr_canaries_before=("EMP-90421",),
        ocr_canary_extractor=lambda _rgb: ("EMP-90421",),
    )
    assert ok_res.applied is True
    assert ok_res.rolled_back is False
    assert ok_res.fidelity is not None
    assert ok_res.fidelity.passed is True
    assert ok_res.fidelity.ssim >= 0.985
    assert ok_res.fidelity.ink_retention_ratio >= 0.98

    # Guarded attenuation with canary loss -> AUTOMATIC ROLLBACK to bit-identical input
    rb_res = attenuate_faint_watermarks_guarded(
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
    assert rb_res.applied is False
    assert rb_res.rolled_back is True
    assert rb_res.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.CONTENT_LOSS in rb_res.reason_codes
    assert np.array_equal(rb_res.image, wm_bgr)
