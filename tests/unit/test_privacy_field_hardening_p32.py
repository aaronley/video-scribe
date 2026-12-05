"""Targeted unit & adversarial regression tests for P3.2 real-photo field hardening."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from video_scribe.config import PrivacySemanticPolicyConfig
from video_scribe.ingest.enhance import EnhanceMode, detect_screen_photo
from video_scribe.privacy.detectors.qr_detector import QrBarcodeDetector
from video_scribe.privacy.detectors.stego_risk import (
    ImplicitSignalRiskDetector,
    StegoRiskMetrics,
    _classify_metrics,
)
from video_scribe.privacy.pseudonymizer import Pseudonymizer
from video_scribe.privacy.sanitizer import OcrTextBox, sanitize_frame_to_z1
from video_scribe.privacy.semantic_detector import (
    CustomPrivacyDictionary,
    _detect_p1_findings,
)
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.privacy.visual_detector import detect_repeated_visual_marks
from video_scribe.privacy.watermark_cleaner import WatermarkAttenuationMode
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    ImplicitSignalCategory,
    MarkCategory,
    ObservationStatus,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    SourceRef,
)


def _source(frame_id: str = "kf_00001") -> SourceRef:
    return SourceRef(job_id="job_p32_test", source_id="src_p32", frame_id=frame_id)


def _make_qr_grid(size_modules: int = 25) -> np.ndarray:
    grid = np.ones((size_modules, size_modules), dtype=np.uint8) * 255
    rng = np.random.default_rng(42)
    grid[:, :] = (rng.integers(0, 2, size=(size_modules, size_modules)) * 255).astype(np.uint8)
    for r0, c0 in ((0, 0), (0, size_modules - 7), (size_modules - 7, 0)):
        grid[r0 : r0 + 7, c0 : c0 + 7] = 0
        grid[r0 + 1 : r0 + 6, c0 + 1 : c0 + 6] = 255
        grid[r0 + 2 : r0 + 5, c0 + 2 : c0 + 5] = 0
    for i in range(8, size_modules - 8):
        val = 0 if i % 2 == 0 else 255
        grid[6, i] = val
        grid[i, 6] = val
    return grid


def _make_mild_gray_screen_photo(width: int = 1280, height: int = 900) -> np.ndarray:
    """Dim gray screen photo with moderate chroma noise (1.2-1.8) needing Cue 6."""
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    base = 216.0 - 15.0 * (xx / width) - 5.0 * (yy / height)
    moire = 3.2 * np.sin(2.0 * np.pi * (0.09 * xx + 0.06 * yy))
    rng = np.random.default_rng(321)
    # Subtle chromatic Bayer/moire noise (~1.45 chroma_noise, below 1.8 single-cue bar)
    c_b = rng.normal(0.0, 2.3, size=(height, width)).astype(np.float32)
    c_r = rng.normal(0.0, 2.3, size=(height, width)).astype(np.float32)
    noise = rng.normal(0.0, 0.5, size=(height, width)).astype(np.float32)
    bgr = np.stack(
        [
            np.clip(base + moire + noise + c_b, 0, 255),
            np.clip(base + moire + noise, 0, 255),
            np.clip(base + moire + noise + c_r, 0, 255),
        ],
        axis=-1,
    ).astype(np.uint8)
    cv2.putText(
        bgr,
        "8.7 Worked Example Table",
        (100, 140),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.1,
        (20, 20, 22),
        2,
        cv2.LINE_AA,
    )
    return bgr


def test_enhance_auto_multi_cue_screen_photo_vs_clean_digital() -> None:
    photo_bgr = _make_mild_gray_screen_photo()
    photo_ass = detect_screen_photo(photo_bgr)
    assert photo_ass.is_screen_photo is True
    assert "dim_gray_paper" in photo_ass.reasons
    assert "uneven_illumination" in photo_ass.reasons
    assert "periodic_moire_peaks" in photo_ass.reasons
    assert "multi_cue_screen_photo" in photo_ass.reasons

    # Negative control: clean digital screenshot must never false-trigger
    digital = np.full((720, 1280, 3), 252, dtype=np.uint8)
    cv2.putText(
        digital,
        "Clean Digital Specification",
        (90, 120),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (18, 18, 22),
        2,
        cv2.LINE_AA,
    )
    dig_ass = detect_screen_photo(digital)
    assert dig_ass.is_screen_photo is False
    assert dig_ass.confidence == 0.0


def test_sanitizer_watermark_on_upgrades_photo_only_and_preserves_digital_and_boxes(
    tmp_path: Path,
) -> None:
    # 1) Mild gray camera photo (dim_gray_paper + uneven_illumination, score < 0.32 in AUTO)
    #    with deskew enabled + redaction box -> upgraded to ON, whitened, box projected cleanly.
    h, w = 640, 960
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    rng = np.random.default_rng(77)
    bg = 218.0 - 16.0 * (xx / w) + rng.normal(0.0, 0.9, size=(h, w)).astype(np.float32)
    bgr = np.stack([bg, bg, bg], axis=-1)
    wm_layer = np.zeros((h, w), dtype=np.uint8)
    cv2.putText(wm_layer, "INTERNAL_WM", (520, 420), cv2.FONT_HERSHEY_SIMPLEX, 1.0, 255, 2)
    bgr[wm_layer > 80] -= 16.0
    bgr_u8 = np.clip(bgr, 0, 255).astype(np.uint8)
    cv2.putText(
        bgr_u8, "Document Body Text", (80, 160), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (18, 18, 20), 2
    )
    photo_path = tmp_path / "gray_photo.jpg"
    cv2.imwrite(str(photo_path), bgr_u8, [cv2.IMWRITE_JPEG_QUALITY, 92])
    rbox = NormBBox.from_raw(0.10, 0.20, 0.35, 0.30)
    assert rbox is not None

    art = sanitize_frame_to_z1(
        photo_path,
        z1_dir=tmp_path / "z1_photo",
        source=_source("kf_photo"),
        policy_fingerprint="fp_p32_wm",
        image_format="JPEG",
        enhance_mode=EnhanceMode.AUTO,
        enable_deskew=True,
        watermark_attenuation=WatermarkAttenuationMode.ON,
        redaction_boxes=(rbox,),
    )
    z1_rgb = np.array(Image.open(art.output_path).convert("RGB"))
    assert float(np.percentile(z1_rgb, 90)) >= 240.0
    # Redacted region must remain solid black after transform-chain projection
    rx1, ry1 = int(0.14 * w), int(0.23 * h)
    rx2, ry2 = int(0.31 * w), int(0.27 * h)
    assert float(np.mean(z1_rgb[ry1:ry2, rx1:rx2])) < 10.0

    # 2) Clean digital gray-gradient slide (no camera/uneven cues) must NOT be bleached to white
    grad_x = np.linspace(216.0, 222.0, w, dtype=np.float32)
    digital_grad = np.tile(grad_x, (h, 1))
    dig_bgr = np.stack([digital_grad, digital_grad, digital_grad], axis=-1).astype(np.uint8)
    cv2.putText(
        dig_bgr, "Digital Slide Header", (80, 140), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (20, 20, 20), 2
    )
    dig_path = tmp_path / "digital_grad.png"
    cv2.imwrite(str(dig_path), dig_bgr)
    art_dig = sanitize_frame_to_z1(
        dig_path,
        z1_dir=tmp_path / "z1_dig",
        source=_source("kf_dig"),
        policy_fingerprint="fp_p32_wm",
        image_format="PNG",
        enhance_mode=EnhanceMode.AUTO,
        enable_deskew=False,
        watermark_attenuation=WatermarkAttenuationMode.ON,
    )
    z1_dig_rgb = np.array(Image.open(art_dig.output_path).convert("RGB"))
    assert float(np.percentile(z1_dig_rgb, 90)) < 232.0

    # 3) Tiny & constant degenerate images must stay safe (no crash, no forced bleaching)
    tiny_path = tmp_path / "tiny.png"
    cv2.imwrite(str(tiny_path), np.full((16, 16, 3), 200, dtype=np.uint8))
    art_tiny = sanitize_frame_to_z1(
        tiny_path,
        z1_dir=tmp_path / "z1_tiny",
        source=_source("kf_tiny"),
        policy_fingerprint="fp_p32_wm",
        image_format="PNG",
        enhance_mode=EnhanceMode.AUTO,
        enable_deskew=False,
        watermark_attenuation=WatermarkAttenuationMode.ON,
    )
    assert float(np.mean(np.array(Image.open(art_tiny.output_path)))) < 220.0


def test_stego_risk_camera_noise_allow_vs_spoof_and_microdot_escalation() -> None:
    # 1) Authentic 12MP phone camera telemetry (aperiodic Bayer/JPEG chroma kurtosis, fft_snr=1.25)
    camera_metrics = StegoRiskMetrics(
        lsb_pov_score=0.0,
        flat_lsb_entropy=0.9999,
        flat_lsb_transition_rate=0.15,
        flat_msb_fraction=0.02,
        jpeg_blockiness_ratio=1.18,
        jpeg_blockiness_excess=0.30,
        microdot_kurtosis=14.5,
        microdot_density=0.0045,
        residual_fft_peak_snr=1.25,
        background_hf_std=0.62,
        chroma_noise=1.48,
        illumination_unevenness=19.0,
        is_clean_digital=False,
    )
    cat, dec, reasons, _obs, _conf = _classify_metrics(
        camera_metrics, privacy_mode=PrivacyMode.STRICT
    )
    assert dec == PrivacyDecision.ALLOW
    assert cat == ImplicitSignalCategory.ORDINARY_MOIRE_OR_LIGHTING
    assert reasons == ()

    # 2) Spoof attempt: smooth CSS gradient alone (zero sensor/chroma/JPEG cues) MUST still BLOCK
    gradient_spoof = StegoRiskMetrics(
        lsb_pov_score=0.0,
        flat_lsb_entropy=0.0,
        flat_lsb_transition_rate=0.0,
        flat_msb_fraction=0.0,
        jpeg_blockiness_ratio=1.0,
        jpeg_blockiness_excess=0.0,
        microdot_kurtosis=12.0,
        microdot_density=0.0020,
        residual_fft_peak_snr=1.5,
        background_hf_std=0.05,
        chroma_noise=0.0,
        illumination_unevenness=15.0,
        is_clean_digital=False,
    )
    cat_s, dec_s, _rs, _os, _cs = _classify_metrics(
        gradient_spoof, privacy_mode=PrivacyMode.STRICT
    )
    assert dec_s == PrivacyDecision.BLOCK
    assert cat_s == ImplicitSignalCategory.SUSPECTED_PROTECTED_OR_TRACING

    # 3) Camera photo with fft_snr in [2.2, 4.0) MUST escalate to LOCAL_ONLY (never ALLOW)
    camera_mid_fft = StegoRiskMetrics(
        lsb_pov_score=0.0,
        flat_lsb_entropy=0.99,
        flat_lsb_transition_rate=0.15,
        flat_msb_fraction=0.02,
        jpeg_blockiness_ratio=1.15,
        jpeg_blockiness_excess=0.20,
        microdot_kurtosis=12.0,
        microdot_density=0.0020,
        residual_fft_peak_snr=2.8,
        background_hf_std=0.62,
        chroma_noise=1.48,
        illumination_unevenness=19.0,
        is_clean_digital=False,
    )
    cat_m, dec_m, _rm, _om, _cm = _classify_metrics(
        camera_mid_fft, privacy_mode=PrivacyMode.STRICT
    )
    assert dec_m == PrivacyDecision.LOCAL_ONLY
    assert cat_m == ImplicitSignalCategory.UNKNOWN_IMPLICIT_SIGNAL

    # 4) Camera photo with kurtosis in [22, 30) -> LOCAL_ONLY; kurtosis >= 30 -> BLOCK
    camera_high_kurt = StegoRiskMetrics(
        lsb_pov_score=0.0,
        flat_lsb_entropy=0.99,
        flat_lsb_transition_rate=0.15,
        flat_msb_fraction=0.02,
        jpeg_blockiness_ratio=1.15,
        jpeg_blockiness_excess=0.20,
        microdot_kurtosis=25.0,
        microdot_density=0.0020,
        residual_fft_peak_snr=1.2,
        background_hf_std=0.62,
        chroma_noise=1.48,
        illumination_unevenness=19.0,
        is_clean_digital=False,
    )
    _, dec_hk, _, _, _ = _classify_metrics(camera_high_kurt, privacy_mode=PrivacyMode.STRICT)
    assert dec_hk == PrivacyDecision.LOCAL_ONLY

    camera_extreme_kurt = StegoRiskMetrics(
        lsb_pov_score=0.0,
        flat_lsb_entropy=0.99,
        flat_lsb_transition_rate=0.15,
        flat_msb_fraction=0.02,
        jpeg_blockiness_ratio=1.15,
        jpeg_blockiness_excess=0.20,
        microdot_kurtosis=35.0,
        microdot_density=0.0020,
        residual_fft_peak_snr=1.2,
        background_hf_std=0.62,
        chroma_noise=1.48,
        illumination_unevenness=19.0,
        is_clean_digital=False,
    )
    _, dec_ek, _, _, _ = _classify_metrics(camera_extreme_kurt, privacy_mode=PrivacyMode.STRICT)
    assert dec_ek == PrivacyDecision.BLOCK

    # 5) Camera photo WITH genuine periodic microdot lattice (fft_snr >= 4.0) -> BLOCK
    camera_periodic_dots = StegoRiskMetrics(
        lsb_pov_score=0.0,
        flat_lsb_entropy=0.99,
        flat_lsb_transition_rate=0.15,
        flat_msb_fraction=0.02,
        jpeg_blockiness_ratio=1.15,
        jpeg_blockiness_excess=0.20,
        microdot_kurtosis=12.0,
        microdot_density=0.0020,
        residual_fft_peak_snr=4.8,
        background_hf_std=0.62,
        chroma_noise=1.48,
        illumination_unevenness=19.0,
        is_clean_digital=False,
    )
    cat2, dec2, reasons2, _obs2, _conf2 = _classify_metrics(
        camera_periodic_dots, privacy_mode=PrivacyMode.STRICT
    )
    assert dec2 == PrivacyDecision.BLOCK
    assert cat2 == ImplicitSignalCategory.SUSPECTED_PROTECTED_OR_TRACING
    assert ReasonCode.IMPLICIT_SIGNAL_DETECTED in reasons2

    # 6) End-to-end digital microdot lattice -> BLOCK
    detector = ImplicitSignalRiskDetector()
    clean_bgr = np.full((720, 1080, 3), 248, dtype=np.uint8)
    for y in range(20, 700, 24):
        for x in range(20, 1060, 24):
            clean_bgr[y, x, 0] = 220
    res = detector.analyze_frame(
        clean_bgr,
        source_ref=_source(),
        artifact_sha256="a" * 64,
        policy_fingerprint="fp_stego",
        privacy_mode=PrivacyMode.STRICT,
    )
    assert res.decision == PrivacyDecision.BLOCK
    assert res.category == ImplicitSignalCategory.SUSPECTED_PROTECTED_OR_TRACING


def test_qr_detector_rejects_glyph_row_keeps_side_by_side_and_small_blurred_qr() -> None:
    detector = QrBarcodeDetector(allow_zxing_import=False)

    # 1) Row of square glyph-like dense boxes (simulating 60px Chinese characters)
    glyph_canvas = np.full((720, 1280, 3), 252, dtype=np.uint8)
    for col in range(8):
        x0 = 120 + col * 84
        y0 = 220
        cv2.rectangle(glyph_canvas, (x0, y0), (x0 + 60, y0 + 60), (25, 25, 25), 3)
        cv2.line(glyph_canvas, (x0 + 18, y0), (x0 + 18, y0 + 60), (25, 25, 25), 3)
        cv2.line(glyph_canvas, (x0 + 40, y0), (x0 + 40, y0 + 60), (25, 25, 25), 3)
        cv2.line(glyph_canvas, (x0, y0 + 20), (x0 + 60, y0 + 20), (25, 25, 25), 3)
        cv2.line(glyph_canvas, (x0, y0 + 42), (x0 + 60, y0 + 42), (25, 25, 25), 3)

    findings_g, evidences_g = detector.detect_frame(
        Image.fromarray(glyph_canvas),
        frame_id="f_glyphs",
        artifact_sha256="b" * 64,
        policy_fingerprint="fp_qr",
    )
    assert findings_g == ()
    qr_ev_g = [e for e in evidences_g if e.detector_id == detector.capability.detector_id]
    assert qr_ev_g and qr_ev_g[0].observation == ObservationStatus.NOT_DETECTED

    # 2) Three side-by-side 64px QR codes in a footer row MUST ALL be detected (no self-suppression)
    grid = _make_qr_grid(25)
    small_qr = cv2.resize(grid, (64, 64), interpolation=cv2.INTER_NEAREST)
    row_canvas = np.full((720, 1280, 3), 252, dtype=np.uint8)
    for x0 in (820, 910, 1000):
        row_canvas[580:644, x0 : x0 + 64] = cv2.cvtColor(small_qr, cv2.COLOR_GRAY2RGB)
    findings_row, _ = detector.detect_frame(
        Image.fromarray(row_canvas),
        frame_id="f_qr_row3",
        artifact_sha256="c" * 64,
        policy_fingerprint="fp_qr",
    )
    assert len(findings_row) >= 3

    # 3) Tiny blurred 36px Version-1 QR code MUST still be detected
    tiny_canvas = np.full((720, 1280, 3), 252, dtype=np.uint8)
    tiny_qr = cv2.resize(_make_qr_grid(21), (36, 36), interpolation=cv2.INTER_AREA)
    tiny_canvas[120:156, 1080:1116] = cv2.cvtColor(tiny_qr, cv2.COLOR_GRAY2RGB)
    findings_tiny, evidences_tiny = detector.detect_frame(
        Image.fromarray(tiny_canvas),
        frame_id="f_qr_36",
        artifact_sha256="d" * 64,
        policy_fingerprint="fp_qr",
    )
    qr_ev_t = [e for e in evidences_tiny if e.detector_id == detector.capability.detector_id]
    assert qr_ev_t and qr_ev_t[0].observation in {
        ObservationStatus.DETECTED,
        ObservationStatus.INCONCLUSIVE,
    }
    assert len(findings_tiny) >= 1


def test_visual_repeat_ignores_distinct_flowchart_nodes_but_catches_boxed_stamps() -> None:
    positions = [
        (100, 120),
        (100, 360),
        (100, 600),
        (520, 360),
        (920, 180),
        (920, 540),
    ]

    # 1) Flowchart nodes with bordered frames + distinct 2-line dark labels
    flowchart = np.full((900, 1280, 3), 240, dtype=np.uint8)
    distinct_labels = [
        ("Input A", "Mode 01"),
        ("Torque B", "Gain 02"),
        ("Slip C", "Ctrl 03"),
        ("Main Hub", "Bus 04"),
        ("Out X", "Ch 05"),
        ("Diag Z", "Flag 06"),
    ]
    for (x0, y0), (line1, line2) in zip(positions, distinct_labels, strict=True):
        cv2.rectangle(flowchart, (x0, y0), (x0 + 210, y0 + 140), (160, 160, 160), 4)
        cv2.putText(
            flowchart,
            line1,
            (x0 + 26, y0 + 58),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.72,
            (150, 150, 150),
            2,
        )
        cv2.putText(
            flowchart,
            line2,
            (x0 + 26, y0 + 106),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.72,
            (150, 150, 150),
            2,
        )
    fc_findings = detect_repeated_visual_marks(
        Image.fromarray(cv2.cvtColor(flowchart, cv2.COLOR_BGR2RGB)),
        source=_source("kf_flowchart"),
    )
    assert [f for f in fc_findings if f.category == MarkCategory.VIS_REPEAT] == []

    # 2) Repeated grayscale BOXED watermark stamps (identical interior text) -> MUST STILL CATCH!
    stamps = np.full((900, 1280, 3), 245, dtype=np.uint8)
    for x0, y0 in positions:
        cv2.rectangle(stamps, (x0, y0), (x0 + 210, y0 + 90), (150, 150, 150), 2)
        cv2.putText(
            stamps,
            "EMP-10234",
            (x0 + 22, y0 + 56),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.85,
            (155, 155, 155),
            2,
            cv2.LINE_AA,
        )
    stamp_findings = detect_repeated_visual_marks(
        Image.fromarray(cv2.cvtColor(stamps, cv2.COLOR_BGR2RGB)),
        source=_source("kf_boxed_stamps"),
    )
    assert len([f for f in stamp_findings if f.category == MarkCategory.VIS_REPEAT]) >= 3

    # 3) Flowchart-like boxes carrying PROTECTED OCR text -> MUST NEVER be suppressed
    prot_ocr = [
        OcrTextBox(
            text="CONFIDENTIAL",
            bbox_norm=NormBBox(
                x1=x0 / 1280.0,
                y1=y0 / 900.0,
                x2=(x0 + 210) / 1280.0,
                y2=(y0 + 140) / 900.0,
            ),
            confidence=0.98,
        )
        for x0, y0 in positions
    ]
    prot_findings = detect_repeated_visual_marks(
        Image.fromarray(cv2.cvtColor(flowchart, cv2.COLOR_BGR2RGB)),
        source=_source("kf_boxed_protected"),
        ocr_boxes=prot_ocr,
    )
    assert any(f.category == MarkCategory.PROTECTED for f in prot_findings)


def test_project_codes_and_high_sensitivity_underscore_boundaries_and_restore() -> None:
    text = (
        "模块（mABS_LSC）的输出总线【mABS_LSC_b_TqLimCtrler】与下界 "
        "mABS_LSC_p_ValMinTqLim_Nm，不应误匹配 XmABS_LSCY 或 LSC_keep。"
    )
    src = _source("kf_ident")
    # Include a 3-char code ("LSC") to verify len < 4 keeps strict underscore boundary
    custom_dict = CustomPrivacyDictionary(project_codes=("mABS_LSC", "LSC"))

    # 1) Direct legacy _detect_p1_findings path
    f_p1 = _detect_p1_findings(text, source=src, dictionary=custom_dict)
    spans_p1 = [text[f.text_span[0] : f.text_span[1]] for f in f_p1 if f.text_span]
    assert spans_p1 == ["mABS_LSC", "mABS_LSC", "mABS_LSC"]

    # 2) CompositeSemanticDetector path + reversible pseudonymization round-trip
    detector = CompositeSemanticDetector()
    ctx = SemanticDetectionContext(dictionary=custom_dict, enabled_languages=("zh", "en"))
    f_p2 = detector.detect_text_findings(text, source=src, context=ctx)
    spans_p2 = [text[f.text_span[0] : f.text_span[1]] for f in f_p2 if f.text_span]
    assert spans_p2 == ["mABS_LSC", "mABS_LSC", "mABS_LSC"]

    pseudo = Pseudonymizer(job_id="job_p32_test", scope="job", reversible=True)
    sanitized = pseudo.pseudonymize_text(text, f_p2, preserve_syntax=True)
    assert "（[PROJECT_001]）" in sanitized
    assert "【[PROJECT_001]_b_TqLimCtrler】" in sanitized
    assert "[PROJECT_001]_p_ValMinTqLim_Nm" in sanitized
    assert "XmABS_LSCY" in sanitized
    assert "LSC_keep" in sanitized

    # Exact round-trip via mapping_snapshot()
    snap = pseudo.mapping_snapshot()
    restored = sanitized
    for ph, entry in snap.items():
        orig = entry["plaintext"] if isinstance(entry, dict) else str(entry)
        restored = restored.replace(ph, orig)
    assert restored == text

    # 3) Policy symmetry: high_sensitivity_terms also honors underscore boundary -> SECRET_BODY
    sem_policy = PrivacySemanticPolicyConfig(high_sensitivity_terms=["mABS_LSC"])
    ctx_hs = SemanticDetectionContext(semantic_policy=sem_policy, enabled_languages=("zh", "en"))
    f_hs = detector.detect_text_findings(
        "信号 mABS_LSC_b_TqLimCtrler 严禁外发", source=src, context=ctx_hs
    )
    assert any(
        f.category == MarkCategory.SECRET_BODY
        and f.detector_id == "privacy.semantic.org.high_sensitivity"
        for f in f_hs
    )


def test_parse_mermaid_chart_supports_ampersand_chains_and_multiline_labels() -> None:
    from video_scribe.privacy.projection import _parse_mermaid_chart

    diagram = """
    flowchart TD
        A[控滑状态
        状态码] --> B(状态码)
        C[滑移计算
        滑移三量] --> D(滑移量)
        E[车轮输入 & 传感器] --> F(物理量)
        B & D & F --> K[滑移量控制
        判定 调度 限扭]
        K -->|输出| L[8 维限扭总线] --> M[扭矩输出
        按通道分发]
        K --> N[轮速状态码] & P[轮级上限]
    """
    nodes, edges = _parse_mermaid_chart(diagram)
    # Multi-line labels and '&' inside bracket labels preserved cleanly
    assert "控滑状态 状态码" in nodes
    assert "车轮输入 & 传感器" in nodes
    assert "滑移量控制 判定 调度 限扭" in nodes
    # Multi-source '&' edges expanded completely
    assert ("状态码", "", "滑移量控制 判定 调度 限扭") in edges
    assert ("滑移量", "", "滑移量控制 判定 调度 限扭") in edges
    assert ("物理量", "", "滑移量控制 判定 调度 限扭") in edges
    # Chained edges (K -->|输出| L --> M) and multi-target '&' edges expanded
    assert ("滑移量控制 判定 调度 限扭", "输出", "8 维限扭总线") in edges
    assert ("8 维限扭总线", "", "扭矩输出 按通道分发") in edges
    assert ("滑移量控制 判定 调度 限扭", "", "轮速状态码") in edges
    assert ("滑移量控制 判定 调度 限扭", "", "轮级上限") in edges
    # Bounded fan-out against adversarial large A1 & ... & A20 --> B1 & ... & B20
    big_srcs = " & ".join(f"S{i}" for i in range(20))
    big_dsts = " & ".join(f"T{i}" for i in range(20))
    _, big_edges = _parse_mermaid_chart(f"flowchart LR\n{big_srcs} --> {big_dsts}")
    assert len(big_edges) <= 64


def test_parse_mermaid_chart_adversarial_security_and_h7_bounds() -> None:
    import time

    from video_scribe.config import PrivacyConfig
    from video_scribe.privacy.projection import _parse_mermaid_chart, build_h7_task_projection
    from video_scribe.schemas.document_ir import BlockType, DocumentBlock
    from video_scribe.schemas.privacy import (
        PrivacyDecision,
        ProcessingProfile,
        ReasonCode,
        SourceClassification,
        TaskKind,
    )

    # 1) Empty / None / bytes / malformed inputs return cleanly without raising
    assert _parse_mermaid_chart("") == ((), ())
    assert _parse_mermaid_chart("   \n  ") == ((), ())
    assert _parse_mermaid_chart(None) == ((), ())  # type: ignore[arg-type]
    assert _parse_mermaid_chart(b"flowchart TD\n--> C[secret]") == ((), ())  # type: ignore[arg-type]

    # 2) Linear-time anti-ReDoS & anti-O(N^2) hyphen-run guarantee
    redos_payload = "flowchart TD\n" + ("A" * 300) + "[" + (" " * 300) + "!"
    t0 = time.perf_counter()
    _parse_mermaid_chart(redos_payload)
    _parse_mermaid_chart("flowchart TD\n" + ("-" * 16000))
    assert time.perf_counter() - t0 < 0.25

    # 3) Quoted bracket, bare inch-mark '"', escaped '\\"', & overflow flush NEVER leak %% paths
    quoted_with_comment = (
        'flowchart TD\n'
        '    A["[Draft"] --> B\n'
        '    %% internal_note[C:\\Users\\alice\\secret.docx]\n'
        '    C[Real] --> D[Target]\n'
    )
    nodes, edges = _parse_mermaid_chart(quoted_with_comment)
    assert all("secret.docx" not in n for n in nodes)
    assert ("[Draft", "", "B") in edges
    assert ("Real", "", "Target") in edges
    assert ("B", "", "Target") not in edges

    unclosed_with_comment = (
        'flowchart TD\n'
        '    A[unclosed\n'
        '    %% internal_note[C:\\Users\\alice\\secret.docx]\n'
        '    C[Real] --> D[Target]\n'
    )
    nodes_u, edges_u = _parse_mermaid_chart(unclosed_with_comment)
    assert all("secret.docx" not in n for n in nodes_u)
    assert ("Real", "", "Target") in edges_u

    inch_and_backslash = (
        'flowchart TD\n'
        '    A[5" pipe] --> B %% C:\\Users\\alice\\secret.docx\n'
        '    C[3" valve] --> D\n'
        '    E -->|5" pipe| F %% & leak[C:\\Users\\alice\\secret.docx]\n'
        '    G -->|3" valve| H\n'
        '    W["C:\\\\"] --> T[Target]\n'
        '    P["dir\\\\"] --> Q %% C:\\Users\\alice\\secret.docx "end]\n'
    )
    nodes_q, edges_q = _parse_mermaid_chart(inch_and_backslash)
    assert all("secret.docx" not in n for n in nodes_q)
    assert ('5" pipe', "", "B") in edges_q
    assert ('3" valve', "", "D") in edges_q
    assert ("E", '5" pipe', "F") in edges_q
    assert ("C:\\\\", "", "Target") in edges_q
    assert ("dir\\\\", "", "Q") in edges_q

    overflow_quote = (
        'flowchart TD\n'
        '    A["' + ("x" * 2000) + "\n"
        '    C[Real] --> D %% & leak[C:\\Users\\alice\\secret.docx ' + ("z" * 60) + "]\n"
    )
    nodes_ov, edges_ov = _parse_mermaid_chart(overflow_quote)
    assert all("secret.docx" not in n for n in nodes_ov)
    assert all("secret.docx" not in part for e in edges_ov for part in e)

    # 4) Directives (YAML frontmatter, accDescr, accTitle, subgraph[...], multi-line click/subgraph)
    directives_diagram = (
        "---\n"
        "title: C:\\Users\\alice\\secret.docx\n"
        "---\n"
        "flowchart TD\n"
        "    accTitle: C:\\Users\\alice\\secret.docx\n"
        "    accDescr {\n"
        "        Source C:\\Users\\alice\\secret.docx\n"
        "    }\n"
        "    subgraph[C:\\Users\\alice\\secret.docx]\n"
        "        A --> B\n"
        "    end\n"
        "    subgraph sg1[Title\n"
        "        leak1[C:\\Users\\alice\\secret.docx]]\n"
        "    end\n"
        '    click A "line1\n'
        '        leak2[C:\\Users\\alice\\secret.docx]"\n'
        "    C[Real] --> D[Target]\n"
    )
    nodes_d, edges_d = _parse_mermaid_chart(directives_diagram)
    assert all("secret.docx" not in n for n in nodes_d)
    assert "title" not in nodes_d and "accTitle" not in nodes_d
    assert ("A", "", "B") in edges_d
    assert ("Real", "", "Target") in edges_d

    # 5) Mismatched inner parens, half-open interval edge labels, & arrows inside labels
    mismatched_and_intervals = (
        'flowchart TD\n'
        '    A[1) Step one\n'
        '    2) Step two] --> B\n'
        '    X["1) Foo & Bar"] & Y --> Z\n'
        '    I1 -->|range [0, 1)| I2\n'
        '    I3[Next] --> I4[End]\n'
        '    I5[Step3] --> I6[Step4]\n'
    )
    nodes_m, edges_m = _parse_mermaid_chart(mismatched_and_intervals)
    assert ("1) Step one 2) Step two", "", "B") in edges_m
    assert ("1) Foo & Bar", "", "Z") in edges_m
    assert ("Y", "", "Z") in edges_m
    assert "Bar" not in nodes_m
    assert ("I1", "range [0, 1)", "I2") in edges_m
    assert ("Next", "", "End") in edges_m
    assert ("Step3", "", "Step4") in edges_m
    assert ("I2", "", "End") not in edges_m

    inner_arrow = (
        'flowchart TD\n'
        '    A[x --> y] --> B[end]\n'
        '    C["p --> q"] --> D\n'
        '    E[u -->|lbl| v] --> F\n'
        '    G--->H\n'
    )
    nodes_a, edges_a = _parse_mermaid_chart(inner_arrow)
    assert edges_a == (
        ("x --> y", "", "end"),
        ("p --> q", "", "D"),
        ("u -->|lbl| v", "", "F"),
        ("G", "", "H"),
    )
    assert "y" not in nodes_a

    # 6) Word-boundary directives, inline comments, semicolons, and double-bracket shapes
    edge_syntax = (
        "flowchart TD\n"
        "    End[Done] --> Next\n"
        "    style_a[Style A] --> graph_b[Graph B]\n"
        "    S1 --> S2; S3 --> S4\n"
        "    P1 --> P2 %% P3 --> P4\n"
        "    Sub[[Subroutine]] --> Circ((Circle))\n"
    )
    nodes_s, edges_s = _parse_mermaid_chart(edge_syntax)
    assert ("Done", "", "Next") in edges_s
    assert ("Style A", "", "Graph B") in edges_s
    assert ("S1", "", "S2") in edges_s
    assert ("S3", "", "S4") in edges_s
    assert ("S2", "", "S3") not in edges_s
    assert ("P1", "", "P2") in edges_s
    assert "P3" not in nodes_s and "P4" not in nodes_s
    assert ("Subroutine", "", "Circle") in edges_s

    def _project_chart(
        mermaid_code: str | None = None,
        chart_structures: dict[str, dict[str, object]] | None = None,
    ):
        return build_h7_task_projection(
            [
                DocumentBlock(
                    block_id="f_test",
                    block_type=BlockType.FIGURE,
                    mermaid_code=mermaid_code,
                )
            ],
            processing_profile=ProcessingProfile.TASK_MINIMAL,
            task_kind=TaskKind.CHART_REBUILD,
            job_id="job-p32",
            task_id="task-p32",
            model_id="demo-model",
            destination_id="demo-dest",
            source_authorization_ref="auth-p32",
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            h6_decision_floor=PrivacyDecision.ALLOW,
            policy_fingerprint="fp-p32",
            validator_profile="strict",
            expiry_utc="2099-01-01T00:00:00Z",
            chart_structures_by_block=chart_structures,
            privacy_config=PrivacyConfig.strict_default(),
        )

    # 7) Global caps aligned with ProjectedTaskBlock (<=256 nodes, <=512 edges) + PII masking
    nine_lines = ["flowchart LR"]
    for row in range(9):
        srcs = " & ".join(f"L{row}S{i}" for i in range(8))
        dsts = " & ".join(f"L{row}T{i}" for i in range(8))
        nine_lines.append(f"    {srcs} --> {dsts}")
    nodes_h, edges_h = _parse_mermaid_chart("\n".join(nine_lines))
    assert len(nodes_h) <= 256
    assert len(edges_h) <= 512

    bundle = _project_chart(
        "flowchart TD\n"
        + "\n".join(nine_lines[1:10])
        + "\n    PII[Owner\n    alice@example.com] -->|notify| Dst[Done]\n"
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.content is not None
    assert len(bundle.content.blocks[0].chart_edges) == 512
    assert b"alice@example.com" not in bundle.wire_body_bytes
    assert any(
        node.startswith("Owner ") and "alice@example.com" not in node
        for node in bundle.content.blocks[0].chart_nodes
    )

    # 8) P0-1 regression: NEVER truncate secrets/PII across char 256 or hide secrets past node #256
    # 8a) Explicit credentials (at word boundary or past node #256) fail closed on CREDENTIAL
    credential_cases = [
        f"flowchart TD\n    N1[{'A' * 240} AKIAIOSFODNN7EXAMPLE] --> N2[Done]\n",
        f"flowchart TD\n    N1[{'A' * 244} sk-1234567890abcdefghijklmnop] --> N2[Done]\n",
        f"flowchart TD\n    N1 -->|{'A' * 240} AKIAIOSFODNN7EXAMPLE| N2\n",
        "flowchart TD\n"
        + "\n".join(f"    N{i}[ok]" for i in range(256))
        + "\n    N256[AKIAIOSFODNN7EXAMPLE] --> N0\n",
    ]
    for case in credential_cases:
        res = _project_chart(case)
        assert res.decision == PrivacyDecision.BLOCK
        assert ReasonCode.CREDENTIAL_DETECTED in res.reason_codes
        assert res.wire_body_bytes == b""

    # 8b) No-space padded secrets & straddling PII fail closed (BLOCK, zero wire bytes)
    for straddle_case in (
        f"flowchart TD\n    N1[{'A' * 240}AKIAIOSFODNN7EXAMPLE] --> N2[Done]\n",
        f"flowchart TD\n    N1[{'A' * 244}sk-1234567890abcdefghijklmnop] --> N2[Done]\n",
        f"flowchart TD\n    N_{'A' * 238}AKIAIOSFODNN7EXAMPLE --> B\n",
        f"flowchart TD\n    N1 -->|{'A' * 240}AKIAIOSFODNN7EXAMPLE| N2\n",
        f"flowchart TD\n    N1[{'A' * 245}alice@company.com] --> N2[Done]\n",
        f"flowchart TD\n    N1[{'A' * 242}110101199001011234] --> N2[Done]\n",
    ):
        res_s = _project_chart(straddle_case)
        assert res_s.decision == PrivacyDecision.BLOCK
        assert res_s.wire_body_bytes == b""

    oversized_input = _project_chart("flowchart TD\n" + ("A --> B\n" * 10000))
    assert oversized_input.decision == PrivacyDecision.BLOCK
    assert ReasonCode.PAYLOAD_MISMATCH in oversized_input.reason_codes

    # 9) P1-3 / P1-1 regression: malformed chart_structures_by_block & block_id fail closed
    for bad_struct in (
        {"chart_nodes": tuple(f"N{i}" for i in range(300))},
        {"chart_nodes": 12345},
        {"chart_nodes": "secret_string"},
        {"chart_edges": ["abc"]},
        {"chart_series_labels": "abc"},
        {"chart_edges": 123},
        "not_a_dict",
        123,
        ["N1"],
    ):
        bad_bundle = _project_chart(
            mermaid_code="flowchart TD\n A --> B",
            chart_structures={"f_test": bad_struct},  # type: ignore[dict-item]
        )
        assert bad_bundle.decision == PrivacyDecision.BLOCK
        assert ReasonCode.PAYLOAD_MISMATCH in bad_bundle.reason_codes
        assert bad_bundle.wire_body_bytes == b""

    for bad_top_map in (123, ["A"]):
        bad_top = _project_chart(
            mermaid_code="flowchart TD\n A --> B",
            chart_structures=bad_top_map,  # type: ignore[arg-type]
        )
        assert bad_top.decision == PrivacyDecision.BLOCK
        assert ReasonCode.PAYLOAD_MISMATCH in bad_top.reason_codes

    for bad_bid in ("", "../evil", "fig 1"):
        bad_id_bundle = build_h7_task_projection(
            [
                DocumentBlock(
                    block_id=bad_bid,
                    block_type=BlockType.FIGURE,
                    mermaid_code="flowchart TD\n A --> B",
                )
            ],
            processing_profile=ProcessingProfile.TASK_MINIMAL,
            task_kind=TaskKind.CHART_REBUILD,
            job_id="job-p32",
            task_id="task-p32",
            model_id="demo-model",
            destination_id="demo-dest",
            source_authorization_ref="auth-p32",
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            h6_decision_floor=PrivacyDecision.ALLOW,
            policy_fingerprint="fp-p32",
            validator_profile="strict",
            expiry_utc="2099-01-01T00:00:00Z",
            privacy_config=PrivacyConfig.strict_default(),
        )
        assert bad_id_bundle.decision == PrivacyDecision.BLOCK
        assert ReasonCode.PAYLOAD_MISMATCH in bad_id_bundle.reason_codes

    # 10) R3 regressions: stateful quote+comment parity, %%{init}%%, BOM, >16-line accDescr,
    # inner-directive comments/prose, unclosed pipe-before-%%, subgraph inch-mark, flowchart-v2
    r3_leak_cases = [
        'flowchart TD\n    A["Syntax:\n    foo("] --> B %% & leak[C:\\Users\\alice\\secret.docx]\n',
        'flowchart TD\n    A[fn(")] --> B %% ")] --> leak[C:\\Users\\alice\\secret.docx]\n',
        'flowchart TD\n    accDescr {\n        %% author note\n'
        '        leak[C:\\Users\\alice\\secret.docx]\n    }\n    A --> B\n',
        'flowchart TD\n    subgraph sg1[Title\n        %% note\n'
        '        leak[C:\\Users\\alice\\secret.docx]]\n    end\n    A --> B\n',
        'flowchart TD\n    click A "line1\n        %% note\n'
        '        leak[C:\\Users\\alice\\secret.docx]"\n    A --> B\n',
        'flowchart TD\n    accDescr {\n        Graph of internal flow\n'
        '        leak[C:\\Users\\alice\\secret.docx]\n    }\n    A --> B\n',
        'flowchart TD\n    click A "line1\n        click here for details\n'
        '        leak[C:\\Users\\alice\\secret.docx]"\n    A --> B\n',
        'flowchart TD\n    accDescr {\n'
        + ("        desc line\n" * 20)
        + '        leak[C:\\Users\\alice\\secret.docx]\n    }\n    A --> B\n',
        '%%{\n  init: {"theme": "dark"}\n'
        '  note: "a & leak[C:\\Users\\alice\\secret.docx]"\n}%%\nflowchart TD\n    A --> B\n',
        '\ufeff---\ntitle: a & leak[C:\\Users\\alice\\secret.docx]\n---\n'
        'flowchart TD\n    A --> B\n',
        'flowchart TD\n    A -->|broken %% comment | leak[C:\\Users\\alice\\secret.docx]\n',
    ]
    for r3_case in r3_leak_cases:
        n_r3, e_r3 = _parse_mermaid_chart(r3_case)
        assert all("secret.docx" not in n for n in n_r3), f"Leaked node in: {r3_case!r}"
        assert all("secret.docx" not in p for e in e_r3 for p in e), f"Leaked edge in: {r3_case!r}"
        res_r3 = _project_chart(r3_case)
        assert b"secret.docx" not in res_r3.wire_body_bytes

    # Valid multiline quoted label with '%%' on line 2, subgraph inch-mark, and flowchart-v2
    n_pct, e_pct = _parse_mermaid_chart(
        'flowchart TD\n    A["Progress:\n    50%% done"] --> B[Next]\n    C[Real] --> D[Target]\n'
    )
    assert ("Progress: 50%% done", "", "Next") in e_pct
    assert ("Real", "", "Target") in e_pct

    _, e_sub = _parse_mermaid_chart(
        'flowchart TD\n    subgraph 5" Pipe System\n        A[Valve] --> B[Pump]\n    end\n'
    )
    assert ("Valve", "", "Pump") in e_sub

    n_v2, e_v2 = _parse_mermaid_chart("flowchart-v2 TD\n    A[Start] --> B[End]\n")
    assert n_v2 == ("Start", "End")
    assert e_v2 == (("Start", "", "End"),)

    # Multi-MB oversized mermaid_code fails closed fast (<0.1s) before scanning
    t_big = time.perf_counter()
    big_res = _project_chart("flowchart TD\n" + ("A --> B\n" * 200_000))
    assert big_res.decision == PrivacyDecision.BLOCK
    assert ReasonCode.PAYLOAD_MISMATCH in big_res.reason_codes
    assert time.perf_counter() - t_big < 0.25

    # 11) R4 regressions: ;-chained directives, subgraph"Title, meta="foo }", inline %%{,
    # control-char line split (\x0c), multiline quote starting with 'end ', single-line dir;stmt
    r4_leak_cases = [
        "flowchart TD\n    A --> B; accDescr {\n        %% comment\n"
        "        leak[C:\\Users\\alice\\secret.docx]\n    }\n    C --> D\n",
        "flowchart TD\n    A --> B; accDescr {\n        Graph of internal flow\n"
        "        leak[C:\\Users\\alice\\secret.docx]\n    }\n    C --> D\n",
        "flowchart TD\n    A --> B; accDescr {\n"
        + ("        desc\n" * 18)
        + "        leak[C:\\Users\\alice\\secret.docx]\n    }\n    C --> D\n",
        "flowchart TD\n    A --> B; subgraph sg1[Title\n        %% note\n"
        "        leak[C:\\Users\\alice\\secret.docx]]\n    end\n",
        'flowchart TD\n    A --> B; click A "line1\n        %% note\n'
        '        leak[C:\\Users\\alice\\secret.docx]"\n',
        'flowchart TD\n    subgraph"Title\n'
        '        leak[C:\\Users\\alice\\secret.docx]"\n    end\n    A --> B\n',
        'flowchart TD\n    accDescr {\n        meta="foo }"\n'
        '        leak[C:\\Users\\alice\\secret.docx]\n    }\n    A --> B\n',
        'flowchart TD\n    accDescr {\n        author:"alice}"\n'
        '        leak[C:\\Users\\alice\\secret.docx]\n    }\n    A --> B\n',
        'flowchart TD\n    subgraph sg1[Title key="a]"\n'
        '        leak[C:\\Users\\alice\\secret.docx]]\n    end\n    A --> B\n',
        'flowchart TD\n    A --> B %%{\n        init: {"theme": "dark"}\n'
        '        leak[C:\\Users\\alice\\secret.docx]\n    }%%\n    C --> D\n',
        "flowchart TD\n    %% comment\x0cleak[C:\\Users\\alice\\secret.docx]\n    A --> B\n",
        "flowchart TD\n    accTitle: Foo; leak[C:\\Users\\alice\\secret.docx]\n    A --> B\n",
    ]
    for r4_case in r4_leak_cases:
        n_r4, e_r4 = _parse_mermaid_chart(r4_case)
        assert all("secret.docx" not in n for n in n_r4), f"Leaked node in: {r4_case!r}"
        assert all("secret.docx" not in p for e in e_r4 for p in e), f"Leaked edge in: {r4_case!r}"
        res_r4 = _project_chart(r4_case)
        assert b"secret.docx" not in res_r4.wire_body_bytes

    # P2-2 & P2-3: multiline quoted label with 'end ' on line 2, and single-line directive;stmt
    _, e_end_line = _parse_mermaid_chart(
        'flowchart TD\n    A["Step 1:\n    end "] --> B\n    C[Real] --> D[Target]\n'
    )
    assert ("Step 1: end", "", "B") in e_end_line
    assert ("Real", "", "Target") in e_end_line

    _, e_semi_dir = _parse_mermaid_chart("flowchart TD; A[Real] --> B[Target]")
    assert e_semi_dir == (("Real", "", "Target"),)
    _, e_semi_sub = _parse_mermaid_chart(
        "flowchart TD\n    subgraph sg1; A[Real] --> B[Target]; end"
    )
    assert e_semi_sub == (("Real", "", "Target"),)

    # 12) R5 regressions: mid-line %%{...}%% close + chained directive/init, Unicode ws after ';',
    # and multi-line quoted label whose continuation line starts with '%%'
    r5_leak_cases = [
        'flowchart TD\n    %%{ init: {"theme": "dark"} }%% accDescr {\n'
        '        leak[C:\\Users\\alice\\secret.docx]\n    }\n    A --> B\n',
        'flowchart TD\n    %%{\n        init: {"theme": "dark"}\n    }%% accDescr {\n'
        '        leak[C:\\Users\\alice\\secret.docx]\n    }\n    A --> B\n',
        'flowchart TD\n    %%{\n        init: {}\n    }%% %%{\n        init: {}\n'
        '        leak[C:\\Users\\alice\\secret.docx]\n    }%%\n    A --> B\n',
        'flowchart TD\n    A --> B %%{ init: {} }%% %%{\n'
        '        init: {"theme": "dark"}\n        leak[C:\\Users\\alice\\secret.docx]\n'
        '    }%%\n    C --> D\n',
        "flowchart TD\n    A --> B;\u00a0accTitle: Foo; leak[C:\\Users\\alice\\secret.docx]\n"
        "    C --> D\n",
        "flowchart TD\n    A --> B;\u3000accTitle: Foo; leak[C:\\Users\\alice\\secret.docx]\n"
        "    C --> D\n",
        "flowchart TD\n    A --> B;\x0caccTitle: Foo; leak[C:\\Users\\alice\\secret.docx]\n"
        "    C --> D\n",
        "flowchart TD\n    A --> B;\u00a0accDescr {\n        %% comment\n"
        "        leak[C:\\Users\\alice\\secret.docx]\n    }\n    C --> D\n",
    ]
    for r5_case in r5_leak_cases:
        n_r5, e_r5 = _parse_mermaid_chart(r5_case)
        assert all("secret.docx" not in n for n in n_r5), f"Leaked node in: {r5_case!r}"
        assert all("secret.docx" not in p for e in e_r5 for p in e), f"Leaked edge in: {r5_case!r}"
        res_r5 = _project_chart(r5_case)
        assert b"secret.docx" not in res_r5.wire_body_bytes

    _, e_init_inline = _parse_mermaid_chart(
        '%%{ init: {"theme": "dark"} }%% flowchart TD; A[Real] --> B[Target]'
    )
    assert e_init_inline == (("Real", "", "Target"),)

    _, e_ml_pct_lead = _parse_mermaid_chart(
        'flowchart TD\n    A["Progress:\n    %% 50 done"] --> B[Next]\n'
    )
    assert e_ml_pct_lead == (("Progress: %% 50 done", "", "Next"),)
