"""Unit tests for Phase 15.5 H2 layered detectors, spaced obfuscation & Z1 recheck."""

from __future__ import annotations

import io
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image

from video_scribe.privacy.detectors.protocol import (
    DetectorBackend,
    DetectorCapability,
    DetectorRegistry,
)
from video_scribe.privacy.detectors.qr_detector import QrBarcodeDetector
from video_scribe.privacy.detectors.ui_chrome_detector import UiChromeIdentityDetector
from video_scribe.privacy.detectors.z1_recheck import run_independent_z1_recheck
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.privacy.visual_detector import (
    inspect_frame_visual,
    inspect_frame_visual_layered,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    EvidenceCoverageStatus,
    MarkCategory,
    ObservationStatus,
    PrivacyDecision,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
    SupportStatus,
)

_SHA256_A = "a" * 64
_SHA256_B = "b" * 64
_POLICY_FP = "fp_h2_test_001"


def _source(source_id: str = "src_h2", frame_id: str = "f_001") -> SourceRef:
    return SourceRef(job_id="job_h2", source_id=source_id, frame_id=frame_id)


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
            f"Paragraph {idx + 1}: RFC 8785 canonical output at 1920x1080 in 24.50 ms.",
            (120, 210 + idx * 44),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (30, 30, 30),
            2,
            cv2.LINE_AA,
        )
    cv2.rectangle(canvas, (140, 420), (1100, 640), (40, 40, 40), 2)
    cv2.line(canvas, (140, 490), (1100, 490), (60, 60, 60), 2)
    cv2.line(canvas, (620, 420), (620, 640), (60, 60, 60), 2)
    return Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))


def _make_synthetic_qr_matrix(size_modules: int = 21) -> np.ndarray:
    """Build a deterministic Version-1 QR-like binary pattern with 3 finder patterns."""
    grid = np.ones((size_modules, size_modules), dtype=np.uint8) * 255
    rng = np.random.default_rng(42)
    data = rng.integers(0, 2, size=(size_modules, size_modules)) * 255
    grid[:, :] = data.astype(np.uint8)

    def _draw_finder(r0: int, c0: int) -> None:
        grid[r0 : r0 + 7, c0 : c0 + 7] = 0
        grid[r0 + 1 : r0 + 6, c0 + 1 : c0 + 6] = 255
        grid[r0 + 2 : r0 + 5, c0 + 2 : c0 + 5] = 0

    _draw_finder(0, 0)
    _draw_finder(0, size_modules - 7)
    _draw_finder(size_modules - 7, 0)
    # Timing patterns
    for i in range(8, size_modules - 8):
        val = 0 if i % 2 == 0 else 255
        grid[6, i] = val
        grid[i, 6] = val
    return grid


def _encode_qr_image(payload: str, size_px: int = 220) -> np.ndarray:
    if hasattr(cv2, "QRCodeEncoder_create"):
        encoder = cv2.QRCodeEncoder_create()
        raw = encoder.encode(payload)
        padded = cv2.copyMakeBorder(raw, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
        return cv2.resize(padded, (size_px, size_px), interpolation=cv2.INTER_NEAREST)
    mat = _make_synthetic_qr_matrix(21)
    padded = cv2.copyMakeBorder(mat, 2, 2, 2, 2, cv2.BORDER_CONSTANT, value=255)
    return cv2.resize(padded, (size_px, size_px), interpolation=cv2.INTER_NEAREST)


def _image_to_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------- QR detector
def test_qr_detector_protocol_and_clean_negative_control() -> None:
    detector = QrBarcodeDetector(allow_zxing_import=False)
    assert isinstance(detector, DetectorBackend)
    assert detector.capability.family == "qr"
    assert detector.is_available() is True
    status, _ = detector.health_check()
    assert status == SupportStatus.SUPPORTED

    clean = _draw_clean_doc()
    findings, evidences = detector.detect_frame(
        clean,
        frame_id="f_clean",
        artifact_sha256=_SHA256_A,
        policy_fingerprint=_POLICY_FP,
    )
    assert findings == ()
    qr_ev = [e for e in evidences if e.detector_id == detector.capability.detector_id]
    unsup_ev = [e for e in evidences if e.support_status == SupportStatus.UNSUPPORTED]
    assert len(qr_ev) == 1
    assert qr_ev[0].observation == ObservationStatus.NOT_DETECTED
    assert len(unsup_ev) == 1
    assert unsup_ev[0].observation == ObservationStatus.INCONCLUSIVE
    assert ReasonCode.UNSUPPORTED_FORMAT in unsup_ev[0].reason_codes


def test_qr_detector_opencv_decoded_and_small_64px_inconclusive() -> None:
    detector = QrBarcodeDetector(allow_zxing_import=False)

    # 1. Standard decodable QR (when QRCodeEncoder_create is available in OpenCV)
    if hasattr(cv2, "QRCodeEncoder_create"):
        canvas = np.full((720, 1280, 3), 255, dtype=np.uint8)
        qr_gray = _encode_qr_image("https://internal.corp.invalid/secret-token-123", size_px=220)
        qr_rgb = cv2.cvtColor(qr_gray, cv2.COLOR_GRAY2RGB)
        canvas[200:420, 500:720] = qr_rgb
        findings, evidences = detector.detect_frame(
            Image.fromarray(canvas),
            frame_id="f_qr_big",
            artifact_sha256=_SHA256_A,
            policy_fingerprint=_POLICY_FP,
        )
        assert any(f.category == MarkCategory.CODE_ID for f in findings)
        assert any(e.observation == ObservationStatus.DETECTED for e in evidences)
        serialized = " ".join(f.model_dump_json() for f in findings)
        assert "secret-token-123" not in serialized

    # 2. Small 64px QR on 720p canvas: must NOT falsely claim NOT_DETECTED when OpenCV fails
    small_canvas = np.full((720, 1280, 3), 252, dtype=np.uint8)
    small_qr = cv2.resize(
        _make_synthetic_qr_matrix(25), (64, 64), interpolation=cv2.INTER_NEAREST
    )
    small_canvas[120:184, 1080:1144] = cv2.cvtColor(small_qr, cv2.COLOR_GRAY2RGB)
    findings_s, evidences_s = detector.detect_frame(
        Image.fromarray(small_canvas),
        frame_id="f_qr_64",
        artifact_sha256=_SHA256_A,
        policy_fingerprint=_POLICY_FP,
    )
    qr_ev_s = [e for e in evidences_s if e.detector_id == detector.capability.detector_id]
    assert qr_ev_s
    assert qr_ev_s[0].observation in {
        ObservationStatus.INCONCLUSIVE,
        ObservationStatus.DETECTED,
    }
    if qr_ev_s[0].observation == ObservationStatus.INCONCLUSIVE:
        assert ReasonCode.LOW_CONFIDENCE in qr_ev_s[0].reason_codes
        assert any(f.policy_reason == ReasonCode.LOW_CONFIDENCE for f in findings_s)


def test_qr_detector_mock_zxingcpp_multiformat() -> None:
    def _pt(x: int, y: int) -> SimpleNamespace:
        return SimpleNamespace(x=x, y=y)

    mock_results = [
        SimpleNamespace(
            valid=True,
            text="DM-SECRET-01",
            bytes=b"DM-SECRET-01",
            format="DataMatrix",
            position=SimpleNamespace(
                top_left=_pt(100, 100),
                top_right=_pt(180, 100),
                bottom_right=_pt(180, 180),
                bottom_left=_pt(100, 180),
            ),
        ),
        SimpleNamespace(
            valid=True,
            text="123456789012",
            bytes=b"123456789012",
            format="Code128",
            position=SimpleNamespace(
                top_left=_pt(300, 200),
                top_right=_pt(520, 200),
                bottom_right=_pt(520, 260),
                bottom_left=_pt(300, 260),
            ),
        ),
    ]
    mock_zxing = SimpleNamespace(
        __version__="2.3.0-mock",
        read_barcodes=lambda _img: mock_results,
    )
    detector = QrBarcodeDetector(zxing_module=mock_zxing)
    assert "datamatrix" in detector.capability.supported_modalities
    clean = _draw_clean_doc(800, 600)
    findings, evidences = detector.detect_frame(
        clean,
        frame_id="f_zxing",
        artifact_sha256=_SHA256_A,
        policy_fingerprint=_POLICY_FP,
    )
    assert len(findings) == 2
    assert all(f.category == MarkCategory.CODE_ID for f in findings)
    assert all(f.evidence_id is not None for f in findings)
    assert all(e.support_status == SupportStatus.SUPPORTED for e in evidences)
    assert all(e.observation == ObservationStatus.DETECTED for e in evidences)
    serialized = " ".join(f.model_dump_json() for f in findings)
    assert "DM-SECRET-01" not in serialized


# --------------------------------------------------------------------------- UI chrome detector
def test_ui_chrome_detector_hits_chrome_and_clean_on_docs() -> None:
    detector = UiChromeIdentityDetector()
    assert isinstance(detector, DetectorBackend)
    assert detector.capability.family == "visual"

    # Negative control: clean white document scan -> 0 findings
    clean = _draw_clean_doc()
    clean_findings, clean_ev = detector.detect_frame(
        clean,
        frame_id="f_doc",
        artifact_sha256=_SHA256_A,
        policy_fingerprint=_POLICY_FP,
    )
    assert clean_findings == ()
    assert len(clean_ev) == 1
    assert clean_ev[0].observation == ObservationStatus.NOT_DETECTED
    assert clean_ev[0].coordinate_space == "frame_norm"

    # Positive control: top browser chrome + bottom OS taskbar + corner avatar pill
    chrome = np.asarray(clean, dtype=np.uint8).copy()
    # Top browser tab/address bar (0..78 px)
    chrome[0:78, :] = (232, 236, 242)
    chrome[77:79, :] = (160, 166, 175)
    # Bottom OS taskbar (672..720 px)
    chrome[672:720, :] = (28, 32, 42)
    chrome[670:672, :] = (90, 96, 110)
    # Top-right corner colored avatar badge (below bar, at corner)
    cv2.rectangle(chrome, (1180, 96), (1236, 152), (45, 110, 220), -1)

    findings, evidences = detector.detect_frame(
        Image.fromarray(chrome),
        frame_id="f_chrome",
        artifact_sha256=_SHA256_A,
        policy_fingerprint=_POLICY_FP,
    )
    assert len(findings) >= 3
    categories = {f.category for f in findings}
    assert MarkCategory.VIS_TEXT in categories
    assert MarkCategory.VIS_LOGO in categories
    assert all(e.coordinate_space == "frame_norm" for e in evidences)
    assert all(e.observation == ObservationStatus.DETECTED for e in evidences)


# --------------------------------------------------------------------------- Spaced semantic
def test_semantic_spaced_obfuscation_closure_and_zero_fp() -> None:
    detector = CompositeSemanticDetector()
    src = _source()

    spaced_text = (
        "Email z h a n g s a n @ c o m p a n y . c o m or alice . chen @ corp . io.\n"
        "URL h t t p s : / / i n t r a n e t . c o r p . l o c a l / a d m i n and "
        "i n t r a n e t . a c m e . c o r p.\n"
        "Keys: s k - p r o j - a b c d e f 1 2 3 4 5 6 and "
        "g h p _ a b c d e f 1 2 3 4 5 6 7 8 9 0 1 2 3 4 and "
        "A K I A I O S F O D N N 7 E X A M P L E."
    )
    findings = detector.detect_text_findings(spaced_text, source=src)
    det_ids = {f.detector_id for f in findings}
    assert "privacy.semantic.email.spaced" in det_ids
    assert "privacy.semantic.internal_url.spaced" in det_ids
    assert "privacy.semantic.internal_domain.spaced" in det_ids
    assert "privacy.semantic.cred.spaced_openai" in det_ids
    assert "privacy.semantic.cred.spaced_github" in det_ids
    assert "privacy.semantic.cred.spaced_aws" in det_ids

    email_spans = [
        spaced_text[f.text_span[0] : f.text_span[1]]
        for f in findings
        if f.detector_id == "privacy.semantic.email.spaced" and f.text_span is not None
    ]
    assert "z h a n g s a n @ c o m p a n y . c o m" in email_spans
    assert "alice . chen @ corp . io" in email_spans

    # Benign technical spec MUST produce zero false positives
    benign = (
        "Release v0.5.0 complies with RFC 8785 at 1920x1080 resolution, "
        "latency 24.50 ms, recall 99.15%, document DOC-2026-001."
    )
    assert detector.detect_text_findings(benign, source=src) == []


def test_semantic_extra_detectors_pluggable_hook() -> None:
    src = _source()

    def _custom_ner(text: str) -> list[PrivacyFinding]:
        idx = text.find("Project Cobalt")
        if idx < 0:
            return []
        return [
            PrivacyFinding(
                finding_id="ner_cobalt_001",
                source=src,
                category=MarkCategory.TEXT_ENTITY,
                confidence=0.91,
                detector_id="privacy.semantic.l2_ner_hook",
                detector_version="0.1.0",
                text_span=(idx, idx + len("Project Cobalt")),
            )
        ]

    det = CompositeSemanticDetector(extra_detectors=[_custom_ner])
    hits = det.detect_text_findings(
        "Discuss Project Cobalt roadmap",
        source=src,
        context=SemanticDetectionContext(),
    )
    assert any(f.detector_id == "privacy.semantic.l2_ner_hook" for f in hits)


# --------------------------------------------------------------------------- Visual + Z1 recheck
def test_visual_detector_layered_flags_backward_compatible() -> None:
    clean = _draw_clean_doc()
    src = _source()
    legacy = inspect_frame_visual(clean, source=src)
    assert legacy.findings == ()
    assert legacy.detector_unavailable is False

    layered = inspect_frame_visual_layered(
        clean, source=src, policy_fingerprint=_POLICY_FP
    )
    assert layered.findings == ()
    assert len(layered.evidences) >= 3


def test_z1_recheck_conflict_fusion_and_unavailable_fail_closed() -> None:
    src = _source()
    clean_bytes = _image_to_png_bytes(_draw_clean_doc())

    # 1. Clean Z1 without required OCR -> ALLOW + COMPLETE
    clean_res = run_independent_z1_recheck(
        clean_bytes,
        source=src,
        policy_fingerprint=_POLICY_FP,
    )
    assert clean_res.decision == PrivacyDecision.ALLOW
    assert clean_res.coverage_status == EvidenceCoverageStatus.COMPLETE

    # 2. Clean visual + residual spaced email / credential via OCR -> tightened monotonically
    def _ocr_with_secret(_img: Image.Image) -> list[OcrTextBox]:
        return [
            OcrTextBox(
                text="s k - p r o j - a b c d e f 1 2 3 4 5 6",
                bbox_norm=NormBBox(x1=0.1, y1=0.2, x2=0.5, y2=0.25),
                confidence=0.95,
            )
        ]

    secret_res = run_independent_z1_recheck(
        clean_bytes,
        source=src,
        policy_fingerprint=_POLICY_FP,
        ocr_provider=_ocr_with_secret,
        require_ocr=True,
    )
    assert secret_res.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in secret_res.reason_codes

    # 3. Clean visual + QR hit via zxingcpp mock -> REVIEW (never overridden by clean visual)
    mock_zxing = SimpleNamespace(
        __version__="2.3.0-mock",
        read_barcodes=lambda _img: [
            SimpleNamespace(valid=True, text="QR", format="QRCode", position=None)
        ],
    )
    qr_res = run_independent_z1_recheck(
        clean_bytes,
        source=src,
        policy_fingerprint=_POLICY_FP,
        qr_detector=QrBarcodeDetector(zxing_module=mock_zxing),
    )
    assert qr_res.decision == PrivacyDecision.REVIEW
    assert any(f.category == MarkCategory.CODE_ID for f in qr_res.findings)

    # 4. Missing required OCR -> INCOMPLETE coverage + DETECTOR_UNAVAILABLE, NEVER ALLOW
    missing_ocr_res = run_independent_z1_recheck(
        clean_bytes,
        source=src,
        policy_fingerprint=_POLICY_FP,
        ocr_provider=None,
        require_ocr=True,
    )
    assert missing_ocr_res.coverage_status == EvidenceCoverageStatus.INCOMPLETE
    assert ReasonCode.DETECTOR_UNAVAILABLE in missing_ocr_res.reason_codes
    assert missing_ocr_res.decision != PrivacyDecision.ALLOW

    # 5. OCR runtime failure -> INCOMPLETE + ERROR + DETECTOR_UNAVAILABLE, NEVER ALLOW
    def _broken_ocr(_img: Image.Image) -> list[OcrTextBox]:
        raise RuntimeError("ocr crash")

    err_res = run_independent_z1_recheck(
        clean_bytes,
        source=src,
        policy_fingerprint=_POLICY_FP,
        ocr_provider=_broken_ocr,
        require_ocr=True,
    )
    assert err_res.coverage_status == EvidenceCoverageStatus.INCOMPLETE
    assert err_res.decision == PrivacyDecision.LOCAL_ONLY
    assert any(e.support_status == SupportStatus.ERROR for e in err_res.evidences)

    # 6. H-T24 bundle digest changes when detector version or model_digest changes
    reg1 = DetectorRegistry()
    reg1.register_detector(
        _StaticDet(
            DetectorCapability(
                detector_id="privacy.custom.ocr",
                detector_version="1.0.0",
                family="ocr",
                supported_modalities=("image",),
                model_digest=_SHA256_A,
                support_status=SupportStatus.SUPPORTED,
            )
        )
    )
    reg2 = DetectorRegistry()
    reg2.register_detector(
        _StaticDet(
            DetectorCapability(
                detector_id="privacy.custom.ocr",
                detector_version="1.0.1",
                family="ocr",
                supported_modalities=("image",),
                model_digest=_SHA256_B,
                support_status=SupportStatus.SUPPORTED,
            )
        )
    )
    r1 = run_independent_z1_recheck(
        clean_bytes, source=src, policy_fingerprint=_POLICY_FP, registry=reg1
    )
    r2 = run_independent_z1_recheck(
        clean_bytes, source=src, policy_fingerprint=_POLICY_FP, registry=reg2
    )
    assert r1.detector_bundle_digest != r2.detector_bundle_digest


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
