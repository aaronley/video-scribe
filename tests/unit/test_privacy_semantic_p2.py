"""P2 multi-engine semantic detection, org rules, OCR fusion, and validator tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from video_scribe.config import (
    CustomSemanticRuleConfig,
    PrivacyConfig,
    PrivacySemanticPolicyConfig,
    validate_safe_regex_pattern,
)
from video_scribe.privacy.models import ImmutableOutboundPayload
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.sanitizer import OcrTextBox, sanitize_text
from video_scribe.privacy.semantic_detector import (
    build_text_redactions,
    detect_text_findings,
)
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
    normalize_text_for_detection,
)
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    MarkCategory,
    PrivacyDecision,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
)


def _source() -> SourceRef:
    return SourceRef(job_id="job_p2", source_id="src_p2", frame_id="f_001")


def _box(
    text: str, x1: float, y1: float, x2: float, y2: float, confidence: float = 0.99
) -> OcrTextBox:
    return OcrTextBox(
        text=text,
        bbox_norm=NormBBox(x1=x1, y1=y1, x2=x2, y2=y2),
        confidence=confidence,
    )


def test_all_seven_languages_detected() -> None:
    samples = {
        "zh": "社外秘 机密",
        "ja": "極秘 取扱注意",
        "ko": "대외비 기밀",
        "de": "streng geheim vertraulich",
        "fr": "strictement confidentiel diffusion restreinte",
        "es": "estrictamente confidencial uso interno",
        "en": "CONFIDENTIAL INTERNAL ONLY",
    }
    for language, text in samples.items():
        findings = detect_text_findings(text, source=_source())
        assert any(f.category == MarkCategory.PROTECTED for f in findings), language
        assert all(
            f.policy_reason in (None, ReasonCode.PROTECTED_MARK)
            for f in findings
            if f.category == MarkCategory.PROTECTED
        )


def test_multilingual_labels_detected() -> None:
    text = (
        "担当者: 山田太郎\n"
        "電話: 03-1234-5678\n"
        "社員番号: E-7788\n"
        "Responsable: Jean Dupont\n"
        "Contacto: María García\n"
        "Mitarbeiternummer: M-9911"
    )
    findings = detect_text_findings(text, source=_source())
    detector_ids = {finding.detector_id for finding in findings}
    assert "privacy.semantic.ml.person" in detector_ids
    assert "privacy.semantic.ml.phone" in detector_ids
    assert "privacy.semantic.ml.emp_id" in detector_ids


def test_zero_width_spaced_out_and_span_remap() -> None:
    text = "A 机\u200b密 B and C O N F I D E N T I A L"
    findings = detect_text_findings(text, source=_source())
    protected = [f for f in findings if f.category == MarkCategory.PROTECTED]
    assert any(f.text_span == (2, 5) for f in protected)
    confident = [
        text[f.text_span[0] : f.text_span[1]].replace(" ", "")
        for f in protected
        if f.text_span is not None
    ]
    assert "CONFIDENTIAL" in confident
    ops = build_text_redactions(text, findings)
    sanitized = sanitize_text(text, ops)
    assert "机" not in sanitized or "\u200b" not in sanitized
    assert "CONFIDENTIAL" not in sanitized


def test_nfkc_expansion_maps_to_one_original_codepoint() -> None:
    view = normalize_text_for_detection("ﬁle")
    assert view.normalized == "file"
    assert view.map_span(0, 2) == (0, 1)
    assert view.map_span(2, 4) == (1, 3)


def test_expanded_credentials_luhn_and_iban() -> None:
    text = (
        "stripe sk_live_abcdefghijklmnop1234\n"
        "slack xoxb-1234567890-abcdefghij\n"
        "gitlab glpat-abcdefghijklmnopqrstuv\n"
        "google AIzaSyA1234567890abcdefghijklmnopqrstuv\n"
        "azure AccountKey=abcdefghijklmnopqrstuvwxyz0123456789==\n"
        "api_key=Q7f9Lm2Xp8Rt4Vw6Yz1Nc3Kd5Hs7Jb9G\n"
        "card 4111 1111 1111 1111\n"
        "iban GB82WEST12345698765432"
    )
    findings = detect_text_findings(text, source=_source())
    secret = [f for f in findings if f.category == MarkCategory.SECRET_BODY]
    detectors = {f.detector_id for f in secret}
    assert "privacy.semantic.cred.stripe" in detectors
    assert "privacy.semantic.cred.slack" in detectors
    assert "privacy.semantic.cred.gitlab" in detectors
    assert "privacy.semantic.cred.google_api" in detectors
    assert "privacy.semantic.cred.azure_account_key" in detectors
    assert "privacy.semantic.cred.high_entropy" in detectors
    assert "privacy.semantic.cred.card" in detectors
    assert "privacy.semantic.cred.iban" in detectors
    assert all(f.confidence is not None and f.confidence >= 0.9 for f in secret)
    serialized = " ".join(f.model_dump_json() for f in findings)
    assert "sk_live_abcdefghijklmnop1234" not in serialized
    assert "GB82WEST12345698765432" not in serialized


def test_org_custom_rules_and_decision_floor() -> None:
    policy = PrivacySemanticPolicyConfig(
        high_sensitivity_terms=["Project Bluebird"],
        custom_rules=[
            CustomSemanticRuleConfig(
                rule_id="acme_project",
                pattern=r"ACME-\d{4}",
                category=MarkCategory.SECRET_BODY,
                decision_floor=PrivacyDecision.BLOCK,
                policy_reason=ReasonCode.SECRET_BODY,
                confidence=0.94,
            )
        ],
    )
    findings = detect_text_findings(
        "Project Bluebird ACME-2048", source=_source(), semantic_policy=policy
    )
    rule_findings = [
        f
        for f in findings
        if f.detector_id == "privacy.semantic.org_rule.acme_project"
    ]
    assert rule_findings
    assert rule_findings[0].confidence == pytest.approx(0.94)
    config = PrivacyConfig(
        enabled=True,
        require_authorization=False,
        default_decision=PrivacyDecision.ALLOW,
        semantic=policy,
    )
    evaluation = PrivacyPolicyEngine(config).evaluate_findings(
        findings, source_classification=SourceClassification.PUBLIC
    )
    assert evaluation.decision == PrivacyDecision.BLOCK
    assert evaluation.reason_codes == (ReasonCode.SECRET_BODY,)


def test_custom_rule_collision_and_redos_rejection() -> None:
    rule_a = CustomSemanticRuleConfig(
        rule_id="same", pattern=r"AAA-\d+", category=MarkCategory.CODE_ID
    )
    rule_b = CustomSemanticRuleConfig(
        rule_id="same", pattern=r"BBB-\d+", category=MarkCategory.CODE_ID
    )
    policy = PrivacySemanticPolicyConfig(custom_rules=[rule_a, rule_b])
    assert len(policy.custom_rules) == 2
    findings = detect_text_findings(
        "AAA-1 BBB-2", source=_source(), semantic_policy=policy
    )
    spans = {f.text_span for f in findings if f.detector_id == "privacy.semantic.org_rule.same"}
    assert len(spans) == 2

    with pytest.raises(ValidationError):
        CustomSemanticRuleConfig(
            rule_id="redos", pattern=r"(a+)+$", category=MarkCategory.CODE_ID
        )
    with pytest.raises(ValidationError):
        PrivacySemanticPolicyConfig(logo_template_paths=[r"\\server\share\logo.png"])


def test_ocr_cross_box_fusion_negative_gap() -> None:
    boxes = [
        _box("sk_", 0.10, 0.10, 0.20, 0.15),
        _box("live_abcdefghijklmnop", 0.19, 0.11, 0.55, 0.16),
        _box("unrelated", 0.10, 0.60, 0.40, 0.65),
    ]
    findings = CompositeSemanticDetector().detect_ocr_boxes(
        boxes, source=_source(), context=SemanticDetectionContext()
    )
    fused = [
        f
        for f in findings
        if f.category == MarkCategory.SECRET_BODY and f.bbox_norm is not None
    ]
    assert fused
    assert fused[0].bbox_norm is not None
    assert fused[0].bbox_norm.x1 == pytest.approx(0.10)
    assert fused[0].bbox_norm.x2 == pytest.approx(0.55)


def test_ocr_no_fusion_when_lines_differ() -> None:
    boxes = [
        _box("sk_", 0.10, 0.10, 0.20, 0.15),
        _box("live_abcdefghijklmnop", 0.10, 0.50, 0.50, 0.55),
    ]
    findings = CompositeSemanticDetector().detect_ocr_boxes(
        boxes, source=_source(), context=SemanticDetectionContext()
    )
    assert not [
        f
        for f in findings
        if f.category == MarkCategory.SECRET_BODY and f.bbox_norm is not None
    ]


def _validator() -> PrivacyValidator:
    return PrivacyValidator(
        PrivacyPolicyEngine(PrivacyConfig(enabled=True, require_authorization=False))
    )


def test_validator_parity_and_base64_skip() -> None:
    validator = _validator()
    reasons: list[ReasonCode] = []
    decisions: list[PrivacyDecision] = []

    def require(decision: PrivacyDecision, *codes: ReasonCode) -> None:
        decisions.append(decision)
        reasons.extend(codes)

    validator._scan_text("机 密", (), require)
    assert PrivacyDecision.BLOCK in decisions
    assert ReasonCode.PROTECTED_MARK in reasons

    decisions.clear()
    reasons.clear()
    validator._scan_text("sk_live_abcdefghijklmnop1234", (), require)
    assert ReasonCode.CREDENTIAL_DETECTED in reasons

    import base64
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), (255, 255, 255)).save(buffer, format="PNG")
    data_uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    payload = ImmutableOutboundPayload(
        method="POST",
        normalized_url="https://api.example.com/v1/chat",
        destination_id="dest",
        model_id="model",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        content_type="application/json",
        body_bytes=json.dumps({"image": data_uri, "text": "hello"}).encode(),
    )
    decisions.clear()
    reasons.clear()
    validator._check_json_body(payload, (), require)
    assert ReasonCode.UNSUPPORTED_FORMAT not in reasons
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT not in reasons


def test_context_min_confidence_marks_low_confidence() -> None:
    findings = CompositeSemanticDetector().detect_ocr_boxes(
        [_box("sk_live_abcdefghijklmnop1234", 0.1, 0.1, 0.6, 0.2, confidence=0.4)],
        source=_source(),
        context=SemanticDetectionContext(min_confidence_for_auto_redact=0.75),
    )
    assert any(f.policy_reason == ReasonCode.LOW_CONFIDENCE for f in findings)


def test_p1_1_nested_group_overlapping_alternation_redos_rejected() -> None:
    for bad in ("((a|aa))+b", "(((a|a[a-z])))+!", "(?:(?:x|xx)){2,}z", r"(\d|11)+!"):
        with pytest.raises(ValueError, match="overlapping alternations"):
            validate_safe_regex_pattern(bad)


def test_p1_2_ocr_finding_ids_disambiguate_shared_source_id_across_frames() -> None:
    detector = CompositeSemanticDetector()
    src_a = SourceRef(job_id="job-shared", source_id="video_001", frame_id="frame_0001")
    src_b = SourceRef(job_id="job-shared", source_id="video_001", frame_id="frame_0002")
    boxes = [_box("user1@example.com", 0.1, 0.2, 0.4, 0.3, confidence=0.95)]
    fa = detector.detect_ocr_boxes(boxes, source=src_a, context=SemanticDetectionContext())
    fb = detector.detect_ocr_boxes(boxes, source=src_b, context=SemanticDetectionContext())
    assert fa and fb
    assert {f.finding_id for f in fa}.isdisjoint({f.finding_id for f in fb})


def test_p1_2_engine_wires_ocr_deep_scan_and_unique_finding_ids(tmp_path: Path) -> None:
    from PIL import Image

    from video_scribe.privacy.engine import FramePrepareInput, PrivacyEngine

    img_path = tmp_path / "split_ocr.png"
    Image.new("RGB", (200, 100), "white").save(img_path, format="PNG")
    boxes = [
        _box("alice@", 0.10, 0.20, 0.25, 0.30, confidence=0.95),
        _box("corp.invalid", 0.24, 0.20, 0.45, 0.30, confidence=0.95),
        _box("user1@example.com", 0.10, 0.50, 0.45, 0.60, confidence=0.95),
        _box("user2@example.com", 0.10, 0.70, 0.45, 0.80, confidence=0.95),
    ]
    cfg = PrivacyConfig.strict_default()
    engine = PrivacyEngine(
        policy_engine=PrivacyPolicyEngine(cfg),
        ocr_provider=lambda _im: boxes,
    )
    findings = engine.inspect_frame(img_path, source=_source())
    assert any("fused" in f.detector_id or "email" in f.detector_id for f in findings)
    assert any(
        f.bbox_norm is not None and f.bbox_norm.x1 <= 0.11 and f.bbox_norm.x2 >= 0.44
        for f in findings
    )
    ids = [f.finding_id for f in findings]
    assert len(ids) == len(set(ids)), f"colliding finding_ids: {ids}"

    # Standalone texts in prepare_job must honor custom_rules (P1-3)
    custom_cfg = PrivacyConfig.strict_default().model_copy(
        update={
            "semantic": PrivacySemanticPolicyConfig(
                custom_rules=[
                    CustomSemanticRuleConfig(
                        rule_id="secret_code",
                        pattern=r"XPROJ-[0-9]{4}",
                        category=MarkCategory.TEXT_ENTITY,
                        decision_floor=PrivacyDecision.BLOCK,
                    )
                ]
            )
        }
    )
    custom_engine = PrivacyEngine(policy_engine=PrivacyPolicyEngine(custom_cfg))
    outcome = custom_engine.prepare_job(
        job_id="job-txt",
        frames=[FramePrepareInput(image_path=img_path, source=_source())],
        z1_dir=tmp_path / "z1",
        texts={"anchor": "Internal ref XPROJ-9912"},
    )
    assert outcome.decision == PrivacyDecision.BLOCK
    assert "XPROJ-9912" not in outcome.sanitized_texts["anchor"]


def test_p1_3_validator_detects_zero_width_obfuscated_canary() -> None:
    validator = _validator()
    reasons: list[ReasonCode] = []
    decisions: list[PrivacyDecision] = []

    def require(decision: PrivacyDecision, *codes: ReasonCode) -> None:
        decisions.append(decision)
        reasons.extend(codes)

    validator._scan_text("CUSTOM\u200b_CANARY_\ufeff42", ("CUSTOM_CANARY_42",), require)
    assert PrivacyDecision.BLOCK in decisions
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in reasons
