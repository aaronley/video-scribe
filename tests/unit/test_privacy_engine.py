"""Unit tests for Phase 15 Track 1B PrivacyEngine orchestration, decoupling, and latency."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Sequence
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from video_scribe.cancellation import CancelToken, JobCancelledError
from video_scribe.ingest.dewarp import DewarpResult, dewarp_document_image
from video_scribe.ingest.enhance import EnhanceMode, EnhanceResult, enhance_document_image
from video_scribe.privacy.engine import FramePrepareInput, PrivacyEngine
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PolicyEvaluation,
    PrivacyPolicyError,
)
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyJobState,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
    ValidationResult,
)


class _StubPolicyEngine:
    @property
    def policy_fingerprint(self) -> str:
        return "fp_stub_policy_001"

    def evaluate_findings(
        self,
        findings: Sequence[PrivacyFinding],
        *,
        source_classification: SourceClassification,
        authorization: AuthorizationRecord | None = None,
        purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
        destination_id: str | None = None,
    ) -> PolicyEvaluation:
        reasons: list[ReasonCode] = []
        for f in findings:
            if f.category == MarkCategory.SECRET_BODY:
                return PolicyEvaluation(
                    decision=PrivacyDecision.BLOCK,
                    reason_codes=(ReasonCode.CREDENTIAL_DETECTED,),
                    policy_fingerprint=self.policy_fingerprint,
                )
            if f.category == MarkCategory.PROTECTED:
                return PolicyEvaluation(
                    decision=PrivacyDecision.BLOCK,
                    reason_codes=(ReasonCode.PROTECTED_MARK,),
                    policy_fingerprint=self.policy_fingerprint,
                )
            if f.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE:
                reasons.append(ReasonCode.DETECTOR_UNAVAILABLE)

        if reasons:
            return PolicyEvaluation(
                decision=PrivacyDecision.REVIEW,
                reason_codes=tuple(reasons),
                policy_fingerprint=self.policy_fingerprint,
            )
        if authorization is None:
            return PolicyEvaluation(
                decision=PrivacyDecision.LOCAL_ONLY,
                reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
                policy_fingerprint=self.policy_fingerprint,
            )
        return PolicyEvaluation(
            decision=PrivacyDecision.ALLOW,
            reason_codes=(),
            policy_fingerprint=self.policy_fingerprint,
        )


class _StubValidator:
    def __init__(self, policy_fingerprint: str = "fp_stub_policy_001") -> None:
        self._fp = policy_fingerprint

    def validate_candidate_request(
        self,
        payload: ImmutableOutboundPayload,
        *,
        authorization: AuthorizationRecord | None = None,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        known_canaries: Sequence[str] = (),
        unreadable_regions: Sequence[NormBBox] = (),
        detector_unavailable: bool = False,
    ) -> ValidationResult:
        body = payload.body_bytes.decode("utf-8", errors="ignore")
        for canary in known_canaries:
            if canary in body:
                return ValidationResult(
                    validation_id="val_stub_canary",
                    decision=PrivacyDecision.BLOCK,
                    policy_fingerprint=self._fp,
                    request_sha256=payload.request_sha256,
                    reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
                    validator_version="1.0.0",
                    checked_at_utc="2026-12-03T00:00:00Z",
                )
        if detector_unavailable:
            return ValidationResult(
                validation_id="val_stub_det",
                decision=PrivacyDecision.REVIEW,
                policy_fingerprint=self._fp,
                request_sha256=payload.request_sha256,
                reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
                validator_version="1.0.0",
                checked_at_utc="2026-12-03T00:00:00Z",
            )
        return ValidationResult(
            validation_id="val_stub_ok",
            decision=PrivacyDecision.ALLOW,
            policy_fingerprint=self._fp,
            request_sha256=payload.request_sha256,
            reason_codes=(),
            validator_version="1.0.0",
            checked_at_utc="2026-12-03T00:00:00Z",
        )


class _StubAuditSink:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def record(
        self,
        *,
        job_id: str,
        event_type: str,
        policy_fingerprint: str,
        decision: PrivacyDecision | None = None,
        purpose: RequestPurpose | None = None,
        destination_id: str | None = None,
        request_sha256: str | None = None,
        approval_id: str | None = None,
        reason_codes: Sequence[ReasonCode] = (),
    ) -> str:
        event_id = f"evt_{len(self.events):03d}"
        self.events.append(
            {
                "event_id": event_id,
                "job_id": job_id,
                "event_type": event_type,
                "decision": decision,
                "reason_codes": tuple(reason_codes),
                "request_sha256": request_sha256,
            }
        )
        return event_id


def _auth(job_id: str = "job_eng_01") -> AuthorizationRecord:
    return AuthorizationRecord(
        authorization_id="auth_001",
        job_id=job_id,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=(
            MarkCategory.TEXT_ENTITY,
            MarkCategory.CODE_ID,
            MarkCategory.IMG_METADATA,
            MarkCategory.VIS_TEXT,
        ),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        allowed_destination_ids=("dest_cloud",),
        issued_at_utc="2026-12-01T00:00:00+00:00",
        expires_at_utc="2099-01-01T00:00:00+00:00",
    )


def _save_clean_png(path: Path, *, width: int = 320, height: int = 240) -> None:
    arr = np.full((height, width, 3), 245, dtype=np.uint8)
    cv2.rectangle(arr, (20, 20), (200, 50), (30, 30, 30), -1)
    Image.fromarray(arr).save(path, format="PNG")


def test_engine_missing_ocr_degrades_conservatively(tmp_path: Path) -> None:
    img_path = tmp_path / "clean.png"
    _save_clean_png(img_path)

    engine = PrivacyEngine(
        policy_engine=_StubPolicyEngine(),
        validator=_StubValidator(),
        ocr_provider=None,
        require_visual_ocr=True,
    )
    outcome = engine.prepare_job(
        job_id="job_no_ocr",
        frames=[
            FramePrepareInput(
                image_path=img_path,
                source=SourceRef(job_id="job_no_ocr", source_id="src_1", frame_id="f_1"),
            )
        ],
        z1_dir=tmp_path / "z1",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth("job_no_ocr"),
        destination_id="dest_cloud",
    )

    assert outcome.decision == PrivacyDecision.REVIEW
    assert outcome.state == PrivacyJobState.REVIEW_REQUIRED
    assert ReasonCode.DETECTOR_UNAVAILABLE in outcome.reason_codes


def test_engine_prepare_job_with_ocr_redaction_and_canary_check(tmp_path: Path) -> None:
    # Rotated JPEG with EXIF orientation 6 and OCR detecting email on upright image
    img = Image.new("RGB", (200, 100), (250, 250, 250))
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x010F] = "PhoneCamera"
    z0_path = tmp_path / "frame_rot.jpg"
    img.save(z0_path, format="JPEG", exif=exif.tobytes(), quality=92)
    z0_sha = hashlib.sha256(z0_path.read_bytes()).hexdigest()

    def _ocr_provider(oriented: Image.Image) -> Sequence[OcrTextBox]:
        assert oriented.size == (100, 200)
        return [
            OcrTextBox(
                text="Contact: CANARY_EMAIL_9941@corp.invalid",
                bbox_norm=NormBBox(x1=0.10, y1=0.20, x2=0.80, y2=0.35),
                confidence=0.95,
            )
        ]

    audit = _StubAuditSink()
    engine = PrivacyEngine(
        policy_engine=_StubPolicyEngine(),
        validator=_StubValidator(),
        audit_logger=audit,
        ocr_provider=_ocr_provider,
        require_visual_ocr=True,
    )

    outcome = engine.prepare_job(
        job_id="job_eng_01",
        frames=[
            FramePrepareInput(
                image_path=z0_path,
                source=SourceRef(job_id="job_eng_01", source_id="src_01", frame_id="f_01"),
                text_context="员工 CANARY_EMP_88120 邮箱 CANARY_EMAIL_9941@corp.invalid",
            )
        ],
        z1_dir=tmp_path / "z1",
        texts={"anchor": "负责人：张三"},
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth("job_eng_01"),
        destination_id="dest_cloud",
        known_canaries=("CANARY_EMAIL_9941@corp.invalid", "CANARY_EMP_88120"),
    )

    assert hashlib.sha256(z0_path.read_bytes()).hexdigest() == z0_sha
    assert outcome.decision == PrivacyDecision.ALLOW
    assert outcome.state == PrivacyJobState.CANDIDATE_READY
    assert len(outcome.artifacts) == 1
    assert len(outcome.artifacts[0].artifact_ref.unreadable_regions) == 1
    assert "CANARY_EMAIL_9941@corp.invalid" not in outcome.sanitized_texts["f_01"]
    assert "CANARY_EMP_88120" not in outcome.sanitized_texts["f_01"]
    assert "张三" not in outcome.sanitized_texts["anchor"]
    assert outcome.validation is not None and outcome.validation.decision == PrivacyDecision.ALLOW
    assert [e["event_type"] for e in audit.events] == ["INSPECT", "VALIDATE"]


def test_engine_blocks_protected_and_credentials_with_default_fallback(tmp_path: Path) -> None:
    img_path = tmp_path / "clean.png"
    _save_clean_png(img_path)

    engine = PrivacyEngine()
    outcome = engine.prepare_job(
        job_id="job_block",
        frames=[
            FramePrepareInput(
                image_path=img_path,
                source=SourceRef(job_id="job_block", source_id="src_blk", frame_id="f_1"),
                text_context="api_key = sk-fake-canary-00000000000000000000",
            )
        ],
        z1_dir=tmp_path / "z1",
    )

    assert outcome.decision == PrivacyDecision.BLOCK
    assert outcome.state == PrivacyJobState.BLOCKED
    assert outcome.artifacts == ()
    assert ReasonCode.CREDENTIAL_DETECTED in outcome.reason_codes

    with pytest.raises(PrivacyPolicyError):
        engine.prepare_frame(
            img_path,
            z1_dir=tmp_path / "z1",
            source=SourceRef(job_id="job_block", source_id="src_blk", frame_id="f_1"),
            text_context="CONFIDENTIAL: DO NOT DISTRIBUTE",
        )


def test_engine_respects_cancel_token(tmp_path: Path) -> None:
    img_path = tmp_path / "clean.png"
    _save_clean_png(img_path)

    token = CancelToken()
    token.cancel("cancelled", "user aborted")
    engine = PrivacyEngine(policy_engine=_StubPolicyEngine(), validator=_StubValidator())

    with pytest.raises(JobCancelledError):
        engine.prepare_job(
            job_id="job_cancel",
            frames=[
                FramePrepareInput(
                    image_path=img_path,
                    source=SourceRef(job_id="job_cancel", source_id="src_1", frame_id="f_1"),
                )
            ],
            z1_dir=tmp_path / "z1",
            cancel_token=token,
        )


def test_ingest_dewarp_and_enhance_expose_matrices() -> None:
    # Tilted white sheet for dewarp homography
    canvas = np.full((480, 640, 3), 20, dtype=np.uint8)
    quad = np.array([[100, 60], [540, 80], [570, 420], [80, 400]], dtype=np.int32)
    cv2.fillConvexPoly(canvas, quad, (240, 240, 240))
    for r in range(5):
        cv2.rectangle(canvas, (140, 120 + r * 45), (460, 136 + r * 45), (30, 30, 30), -1)

    d_off: DewarpResult = dewarp_document_image(canvas, mode="off")
    assert d_off.applied is False
    assert d_off.homography is None

    d_on: DewarpResult = dewarp_document_image(canvas, mode="on")
    assert d_on.applied is True
    assert d_on.homography is not None and len(d_on.homography) == 9

    # Clean digital screenshot -> enhance OFF / AUTO returns deskew_matrix=None
    e_off: EnhanceResult = enhance_document_image(canvas, mode=EnhanceMode.OFF)
    assert e_off.applied is False
    assert e_off.deskew_matrix is None

    # Tilted text lines with EnhanceMode.ON -> deskew applied and 6-float matrix exposed
    skew_src = np.full((400, 600, 3), 240, dtype=np.uint8)
    for row in range(8):
        cv2.putText(
            skew_src,
            f"Document line {row}: matrix export test",
            (40, 50 + row * 40),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.7,
            (20, 20, 20),
            2,
        )
    rot_mat = cv2.getRotationMatrix2D((300.0, 200.0), 2.2, 1.0)
    tilted = cv2.warpAffine(skew_src, rot_mat, (600, 400), borderValue=(240, 240, 240))
    e_on = enhance_document_image(tilted, mode=EnhanceMode.ON, enable_deskew=True)
    assert e_on.applied is True
    assert abs(e_on.skew_angle_deg) >= 0.35
    assert e_on.deskew_matrix is not None and len(e_on.deskew_matrix) == 6


def test_single_frame_cpu_preprocessing_latency_p95_under_150ms(tmp_path: Path) -> None:
    # Synthesize a realistic 1920x1080 clean digital slide frame
    arr = np.full((1080, 1920, 3), 250, dtype=np.uint8)
    cv2.rectangle(arr, (80, 60), (1840, 140), (30, 30, 30), -1)
    for row in range(12):
        cv2.rectangle(arr, (100, 200 + row * 60), (1400, 224 + row * 60), (45, 45, 45), -1)
    img_path = tmp_path / "slide_1080p.png"
    Image.fromarray(arr).save(img_path, format="PNG")

    engine = PrivacyEngine(policy_engine=_StubPolicyEngine(), validator=_StubValidator())
    source = SourceRef(job_id="job_perf", source_id="src_perf", frame_id="f_perf")
    auth = _auth("job_perf")
    z1_dir = tmp_path / "z1"
    slide_text = (
        "Quarterly Engineering Review\n"
        "Owner: Alice Chen | Email: alice@corp.invalid | 工号: EMP-1042\n"
        "https://wiki.corp.invalid/q4 | Latency: 12.4 ms"
    )

    # Warmup
    engine.prepare_frame(
        img_path,
        z1_dir=z1_dir,
        source=source,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=auth,
        destination_id="dest_cloud",
        text_context=slide_text,
    )

    timings_ms: list[float] = []
    for idx in range(20):
        src_i = SourceRef(job_id="job_perf", source_id=f"src_{idx:02d}", frame_id=f"f_{idx:02d}")
        t0 = time.perf_counter()
        engine.prepare_frame(
            img_path,
            z1_dir=z1_dir,
            source=src_i,
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            authorization=auth,
            destination_id="dest_cloud",
            text_context=slide_text,
        )
        timings_ms.append((time.perf_counter() - t0) * 1000.0)

    p95_ms = float(np.percentile(timings_ms, 95))
    assert p95_ms <= 150.0, f"Single-frame CPU preprocessing p95={p95_ms:.2f}ms exceeded 150ms"
