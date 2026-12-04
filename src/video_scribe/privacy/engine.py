"""Local privacy preprocessing orchestration engine (Track 1B)."""

from __future__ import annotations

import hashlib
import importlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from video_scribe.cancellation import CancelToken
from video_scribe.ingest.enhance import EnhanceMode
from video_scribe.privacy.metadata import _maybe_register_heif, inspect_image_metadata
from video_scribe.privacy.models import (
    AuditSinkProtocol,
    CandidateValidatorProtocol,
    DocumentAdapterResult,
    EnginePrepareOutcome,
    ImmutableOutboundPayload,
    ManualRedactionBox,
    PolicyEvaluation,
    PolicyEvaluatorProtocol,
    PreparedFrameArtifact,
    PrivacyPolicyError,
    PrivacyValidationError,
    SanitizationPlan,
    VisualDetectionConfig,
    compute_manual_boxes_sha256,
)
from video_scribe.privacy.sanitizer import (
    LocalOcrProvider,
    OcrTextBox,
    sanitize_frame_to_z1,
    sanitize_text,
    transform_bbox_step,
)
from video_scribe.privacy.semantic_detector import (
    CustomPrivacyDictionary,
    build_text_redactions,
    detect_text_findings,
)
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.privacy.visual_detector import (
    assess_content_overlap,
    detect_logo_candidates,
    detect_repeated_visual_marks,
    verify_dynamic_frame_identities,
)
from video_scribe.privacy.watermark_cleaner import WatermarkAttenuationMode
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    CoordinateTransformStep,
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

__all__ = [
    "FramePrepareInput",
    "PrivacyEngine",
    "inspect_and_project_document",
]

_DETECTOR_VERSION = "1.0.0"
_VALIDATOR_VERSION = "1.0.0"
_INVERSE_EXIF_ORIENTATION: dict[int, int] = {
    1: 1,
    2: 2,
    3: 3,
    4: 4,
    5: 5,
    6: 8,
    7: 7,
    8: 6,
}
_DECISION_SEVERITY: dict[PrivacyDecision, int] = {
    PrivacyDecision.ALLOW: 0,
    PrivacyDecision.REVIEW: 1,
    PrivacyDecision.LOCAL_ONLY: 2,
    PrivacyDecision.BLOCK: 3,
}


@dataclass(frozen=True, slots=True)
class FramePrepareInput:
    """Single keyframe/image input descriptor for ``PrivacyEngine.prepare_job``."""

    image_path: Path
    source: SourceRef
    text_context: str = ""
    original_filename: str | None = None
    manual_boxes: Sequence[ManualRedactionBox] = ()
    upstream_transforms: Sequence[CoordinateTransformStep] = ()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _is_expired(expires_at_utc: str) -> bool:
    try:
        dt = datetime.fromisoformat(expires_at_utc.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt <= datetime.now(UTC)
    except ValueError:
        return True


def _merge_decisions(*decisions: PrivacyDecision) -> PrivacyDecision:
    worst = PrivacyDecision.ALLOW
    for dec in decisions:
        if _DECISION_SEVERITY[dec] > _DECISION_SEVERITY[worst]:
            worst = dec
    return worst


def _decision_to_job_state(decision: PrivacyDecision) -> PrivacyJobState:
    if decision == PrivacyDecision.BLOCK:
        return PrivacyJobState.BLOCKED
    if decision == PrivacyDecision.LOCAL_ONLY:
        return PrivacyJobState.LOCAL_ONLY
    if decision == PrivacyDecision.REVIEW:
        return PrivacyJobState.REVIEW_REQUIRED
    return PrivacyJobState.CANDIDATE_READY


class _DefaultStrictPolicyEvaluator:
    """Fail-closed fallback policy evaluator used when Track 1A policy module is not injected."""

    def __init__(self) -> None:
        self._fingerprint = hashlib.sha256(b"video_scribe_default_strict_policy_v1").hexdigest()

    @property
    def policy_fingerprint(self) -> str:
        return self._fingerprint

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
        decision = PrivacyDecision.ALLOW

        if source_classification in {
            SourceClassification.SECRET_BODY,
            SourceClassification.PROTECTED_THIRD_PARTY,
        }:
            decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
            reasons.append(
                ReasonCode.SECRET_BODY
                if source_classification == SourceClassification.SECRET_BODY
                else ReasonCode.PROTECTED_MARK
            )
        elif source_classification == SourceClassification.UNKNOWN:
            decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
            reasons.append(ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN)

        for finding in findings:
            if finding.category == MarkCategory.SECRET_BODY:
                decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
                reasons.append(finding.policy_reason or ReasonCode.SECRET_BODY)
            elif finding.category == MarkCategory.PROTECTED:
                decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
                reasons.append(finding.policy_reason or ReasonCode.PROTECTED_MARK)
            elif finding.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE:
                decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
                reasons.append(ReasonCode.DETECTOR_UNAVAILABLE)
            elif finding.policy_reason == ReasonCode.UNSUPPORTED_FORMAT:
                decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
                reasons.append(ReasonCode.UNSUPPORTED_FORMAT)
            elif finding.category == MarkCategory.UNKNOWN_MARK:
                decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
                reasons.append(finding.policy_reason or ReasonCode.UNKNOWN_MARK_RISK)

        if authorization is None:
            decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
            reasons.append(ReasonCode.AUTHORIZATION_MISSING)
        else:
            if authorization.revoked_at_utc is not None:
                decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
                reasons.append(ReasonCode.AUTHORIZATION_REVOKED)
            elif _is_expired(authorization.expires_at_utc):
                decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
                reasons.append(ReasonCode.APPROVAL_EXPIRED)
            if (
                authorization.allowed_purposes
                and purpose not in authorization.allowed_purposes
            ):
                decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
                reasons.append(ReasonCode.AUTHORIZATION_MISSING)
            if (
                destination_id
                and authorization.allowed_destination_ids
                and destination_id not in authorization.allowed_destination_ids
            ):
                decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
                reasons.append(ReasonCode.UNAPPROVED_DESTINATION)

        deduped_reasons = tuple(dict.fromkeys(reasons))
        return PolicyEvaluation(
            decision=decision,
            reason_codes=deduped_reasons,
            policy_fingerprint=self._fingerprint,
        )


class _DefaultStrictCandidateValidator:
    """Fail-closed fallback candidate validator inspecting frozen outbound payload bytes."""

    def __init__(self, policy_fingerprint: str) -> None:
        self._policy_fingerprint = policy_fingerprint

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
        reasons: list[ReasonCode] = []
        decision = PrivacyDecision.ALLOW
        req_sha = payload.request_sha256

        decoded_text = payload.body_bytes.decode("utf-8", errors="ignore")
        for canary in known_canaries:
            if canary and canary in decoded_text:
                decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
                reasons.append(ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
                break

        if decoded_text:
            probe_source = SourceRef(
                job_id=payload.job_id or "val_job",
                source_id="candidate_payload",
            )
            residual_findings = detect_text_findings(decoded_text, source=probe_source)
            for finding in residual_findings:
                if finding.category == MarkCategory.SECRET_BODY:
                    decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
                    reasons.append(ReasonCode.CREDENTIAL_DETECTED)
                elif finding.category == MarkCategory.PROTECTED:
                    decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
                    reasons.append(ReasonCode.PROTECTED_MARK)
                else:
                    decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
                    reasons.append(ReasonCode.RESIDUAL_SENSITIVE_CONTENT)

        if detector_unavailable:
            decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
            reasons.append(ReasonCode.DETECTOR_UNAVAILABLE)

        if source_classification in {
            SourceClassification.SECRET_BODY,
            SourceClassification.PROTECTED_THIRD_PARTY,
        }:
            decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
            reasons.append(
                ReasonCode.SECRET_BODY
                if source_classification == SourceClassification.SECRET_BODY
                else ReasonCode.PROTECTED_MARK
            )
        elif source_classification == SourceClassification.UNKNOWN:
            decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
            reasons.append(ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN)

        if authorization is None:
            decision = _merge_decisions(decision, PrivacyDecision.LOCAL_ONLY)
            reasons.append(ReasonCode.AUTHORIZATION_MISSING)
        elif authorization.revoked_at_utc is not None:
            decision = _merge_decisions(decision, PrivacyDecision.BLOCK)
            reasons.append(ReasonCode.AUTHORIZATION_REVOKED)
        elif _is_expired(authorization.expires_at_utc):
            decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
            reasons.append(ReasonCode.APPROVAL_EXPIRED)

        if unreadable_regions and decision == PrivacyDecision.ALLOW:
            # Unreadable masked regions are allowed only when authorized, still traceable.
            pass

        deduped = tuple(dict.fromkeys(reasons))
        return ValidationResult(
            validation_id=f"val_{req_sha[:16]}",
            decision=decision,
            policy_fingerprint=self._policy_fingerprint,
            request_sha256=req_sha,
            reason_codes=deduped,
            validator_version=_VALIDATOR_VERSION,
            checked_at_utc=_utc_now_iso(),
        )


def _lazy_default_policy_engine() -> PolicyEvaluatorProtocol:
    try:
        mod = importlib.import_module("video_scribe.privacy.policy")
        for attr in ("PrivacyPolicyEngine", "PolicyEngine"):
            cls = getattr(mod, attr, None)
            if callable(cls):
                inst = cls()
                if isinstance(inst, PolicyEvaluatorProtocol):
                    return inst
    except Exception:
        pass
    return _DefaultStrictPolicyEvaluator()


def _lazy_default_validator(policy_engine: PolicyEvaluatorProtocol) -> CandidateValidatorProtocol:
    try:
        mod = importlib.import_module("video_scribe.privacy.validator")
        cls = getattr(mod, "PrivacyValidator", None) or getattr(mod, "CandidateValidator", None)
        if callable(cls):
            if hasattr(policy_engine, "config"):
                inst = cls(policy_engine)
            else:
                inst = cls()
            if isinstance(inst, CandidateValidatorProtocol):
                return inst
    except Exception:
        pass
    return _DefaultStrictCandidateValidator(policy_engine.policy_fingerprint)


def inspect_and_project_document(
    path: Path,
    *,
    job_id: str,
    source_id: str,
    policy_engine: PolicyEvaluatorProtocol,
    source_classification: SourceClassification = SourceClassification.UNKNOWN,
    authorization: AuthorizationRecord | None = None,
    cancel_token: CancelToken | None = None,
) -> DocumentAdapterResult:
    """Delegate to the MIT/BSD native document adapters without eager imports."""
    from video_scribe.privacy.adapters import inspect_and_project_document as adapter

    return adapter(
        path,
        job_id=job_id,
        source_id=source_id,
        policy_engine=policy_engine,
        source_classification=source_classification,
        authorization=authorization,
        cancel_token=cancel_token,
    )


_inspect_document_adapter = inspect_and_project_document


class PrivacyEngine:
    """Local-first privacy inspection, Z1 frame sanitization, and validation orchestrator."""

    def __init__(
        self,
        *,
        policy_engine: PolicyEvaluatorProtocol | None = None,
        validator: CandidateValidatorProtocol | None = None,
        audit_logger: AuditSinkProtocol | None = None,
        dictionary: CustomPrivacyDictionary | None = None,
        ocr_provider: LocalOcrProvider | None = None,
        require_visual_ocr: bool = False,
    ) -> None:
        self.policy_engine: PolicyEvaluatorProtocol = (
            policy_engine if policy_engine is not None else _lazy_default_policy_engine()
        )
        self.validator: CandidateValidatorProtocol = (
            validator
            if validator is not None
            else _lazy_default_validator(self.policy_engine)
        )
        self.audit_logger = audit_logger
        self.dictionary = dictionary
        self.ocr_provider = ocr_provider
        self.require_visual_ocr = bool(require_visual_ocr)

    def _audit(
        self,
        *,
        job_id: str,
        event_type: str,
        decision: PrivacyDecision | None = None,
        purpose: RequestPurpose | None = None,
        destination_id: str | None = None,
        request_sha256: str | None = None,
        reason_codes: Sequence[ReasonCode] = (),
    ) -> None:
        if self.audit_logger is None:
            return
        self.audit_logger.record(
            job_id=job_id,
            event_type=event_type,
            policy_fingerprint=self.policy_engine.policy_fingerprint,
            decision=decision,
            purpose=purpose,
            destination_id=destination_id,
            request_sha256=request_sha256,
            reason_codes=reason_codes,
        )

    def _policy_config(self) -> Any:
        return getattr(self.policy_engine, "config", None)

    def _semantic_context(self) -> SemanticDetectionContext:
        config = self._policy_config()
        semantic = getattr(config, "semantic", None)
        checks = getattr(config, "checks", None)
        multilingual = bool(getattr(checks, "multilingual_semantic", True))
        languages = (
            tuple(getattr(semantic, "enabled_languages", ()) or ())
            if multilingual
            else ()
        )
        raw_conf = getattr(semantic, "min_confidence_for_auto_redact", 0.75)
        return SemanticDetectionContext(
            semantic_policy=semantic,
            dictionary=self.dictionary,
            enabled_languages=languages,
            multilingual_enabled=multilingual,
            min_confidence_for_auto_redact=float(0.75 if raw_conf is None else raw_conf),
        )

    def _semantic_detector(self) -> CompositeSemanticDetector:
        detector = getattr(self, "_composite_semantic_detector", None)
        if detector is None:
            detector = CompositeSemanticDetector()
            self._composite_semantic_detector = detector
        return detector

    def inspect_and_project_document(
        self,
        path: Path,
        *,
        job_id: str,
        source_id: str,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        authorization: AuthorizationRecord | None = None,
        cancel_token: CancelToken | None = None,
    ) -> DocumentAdapterResult:
        """Inspect a native document and return its policy-evaluated text projection."""
        return _inspect_document_adapter(
            path,
            job_id=job_id,
            source_id=source_id,
            policy_engine=self.policy_engine,
            source_classification=source_classification,
            authorization=authorization,
            cancel_token=cancel_token,
        )

    def _visual_config(self) -> VisualDetectionConfig:
        config = self._policy_config()
        checks = getattr(config, "checks", None)
        semantic = getattr(config, "semantic", None)
        if config is None:
            return VisualDetectionConfig(
                enable_repeat=False, enable_logo=False, enable_dynamic=False
            )
        raw_overlap = getattr(semantic, "max_body_overlap_ratio", 0.25)
        raw_conf = getattr(semantic, "min_confidence_for_auto_redact", 0.75)
        return VisualDetectionConfig(
            enable_repeat=bool(getattr(checks, "visual_repeat", True)),
            enable_logo=bool(getattr(checks, "visual_logo", True)),
            enable_dynamic=bool(getattr(checks, "visual_dynamic", True)),
            logo_template_paths=tuple(
                str(path) for path in (getattr(semantic, "logo_template_paths", ()) or ())
            ),
            max_body_overlap_ratio=float(0.25 if raw_overlap is None else raw_overlap),
            low_confidence_threshold=float(0.75 if raw_conf is None else raw_conf),
        )

    def _watermark_attenuation_mode(self) -> WatermarkAttenuationMode:
        config = self._policy_config()
        raw = getattr(config, "watermark_attenuation", WatermarkAttenuationMode.OFF)
        if isinstance(raw, WatermarkAttenuationMode):
            return raw
        return WatermarkAttenuationMode(str(raw).strip().lower())

    @staticmethod
    def _inverse_exif_step(
        orientation: int,
        orig_size: tuple[int, int],
        upright_size: tuple[int, int],
    ) -> CoordinateTransformStep | None:
        if orientation == 1 and tuple(orig_size) == tuple(upright_size):
            return None
        return CoordinateTransformStep(
            transform_id="inv_exif_step",
            kind="exif_rotate",
            src_size=(int(upright_size[0]), int(upright_size[1])),
            dst_size=(int(orig_size[0]), int(orig_size[1])),
            params={"orientation": _INVERSE_EXIF_ORIENTATION.get(orientation, 1)},
        )

    @staticmethod
    def _map_finding_bbox(
        finding: PrivacyFinding,
        step: CoordinateTransformStep | None,
    ) -> PrivacyFinding:
        if step is None or finding.bbox_norm is None:
            return finding
        return finding.model_copy(
            update={"bbox_norm": transform_bbox_step(finding.bbox_norm, step)}
        )

    def _detect_box_findings(
        self,
        boxes: Sequence[OcrTextBox],
        *,
        source: SourceRef,
        inverse_step: CoordinateTransformStep | None,
    ) -> list[PrivacyFinding]:
        context = self._semantic_context()
        detector = self._semantic_detector()
        cfg = getattr(self.policy_engine, "config", None)
        checks = getattr(cfg, "checks", None)
        ocr_deep_scan = bool(getattr(checks, "ocr_deep_scan", True))
        if ocr_deep_scan:
            raw_findings = detector.detect_ocr_boxes(boxes, source=source, context=context)
            findings: list[PrivacyFinding] = []
            seen_ids: set[str] = set()
            for idx, item in enumerate(raw_findings):
                mapped_bbox = (
                    transform_bbox_step(item.bbox_norm, inverse_step)
                    if inverse_step is not None and item.bbox_norm is not None
                    else item.bbox_norm
                )
                det_id = (
                    item.detector_id
                    if item.detector_id.startswith("privacy.visual.ocr:")
                    else f"privacy.visual.ocr:{item.detector_id}"
                )
                frame_tag = source.frame_id or "nf"
                fid = item.finding_id
                if fid in seen_ids:
                    fid = f"ocr_{source.source_id}_{frame_tag}_{idx:04d}"
                seen_ids.add(fid)
                findings.append(
                    item.model_copy(
                        update={
                            "finding_id": fid,
                            "detector_id": det_id,
                            "bbox_norm": mapped_bbox,
                        }
                    )
                )
            return findings

        findings = []
        for box_idx, box in enumerate(boxes):
            if not box.text:
                continue
            text_findings = detector.detect_text_findings(
                box.text, source=source, context=context
            )
            if not text_findings:
                continue
            mapped_bbox = (
                transform_bbox_step(box.bbox_norm, inverse_step)
                if inverse_step is not None
                else box.bbox_norm
            )
            for item_idx, tf in enumerate(text_findings):
                conf = tf.confidence
                if box.confidence is not None:
                    box_conf = max(0.0, min(1.0, float(box.confidence)))
                    conf = box_conf if conf is None else min(conf, box_conf)
                frame_tag = source.frame_id or "nf"
                findings.append(
                    tf.model_copy(
                        update={
                            "finding_id": (
                                f"ocr_{source.source_id}_{frame_tag}_{box_idx:03d}_{item_idx:02d}"
                            ),
                            "detector_id": f"privacy.visual.ocr:{tf.detector_id}",
                            "bbox_norm": mapped_bbox,
                            "confidence": conf,
                        }
                    )
                )
        return findings

    def _inspect_upright(
        self,
        image_path: Path,
        *,
        source: SourceRef,
        original_filename: str | None = None,
        cancel_token: CancelToken | None = None,
    ) -> list[PrivacyFinding]:
        """Run OCR + visual detectors on the EXIF-upright image, mapping boxes back to Z0."""
        _maybe_register_heif(image_path, original_filename)
        try:
            with Image.open(image_path) as raw_img:
                raw_img.load()
                exif = raw_img.getexif()
                orientation = int(exif.get(0x0112, 1)) if exif else 1
                orig_size = raw_img.size
                oriented = ImageOps.exif_transpose(raw_img)
                upright = oriented.copy() if oriented is not raw_img else raw_img.copy()
        except (UnidentifiedImageError, OSError):
            return [
                PrivacyFinding(
                    finding_id=f"vis_unsup_{source.source_id}",
                    source=source,
                    category=MarkCategory.UNKNOWN_MARK,
                    confidence=0.0,
                    detector_id="privacy.visual.ocr",
                    detector_version=_DETECTOR_VERSION,
                    policy_reason=ReasonCode.UNSUPPORTED_FORMAT,
                )
            ]

        findings: list[PrivacyFinding] = []
        try:
            inverse_step = self._inverse_exif_step(orientation, orig_size, upright.size)
            boxes: Sequence[OcrTextBox] = ()
            if self.ocr_provider is None:
                if self.require_visual_ocr:
                    findings.append(
                        PrivacyFinding(
                            finding_id=f"vis_unavail_{source.source_id}",
                            source=source,
                            category=MarkCategory.UNKNOWN_MARK,
                            confidence=0.0,
                            detector_id="privacy.visual.ocr",
                            detector_version=_DETECTOR_VERSION,
                            policy_reason=ReasonCode.DETECTOR_UNAVAILABLE,
                        )
                    )
            else:
                try:
                    boxes = self.ocr_provider(upright)
                except Exception:
                    findings.append(
                        PrivacyFinding(
                            finding_id=f"vis_err_{source.source_id}",
                            source=source,
                            category=MarkCategory.UNKNOWN_MARK,
                            confidence=0.0,
                            detector_id="privacy.visual.ocr",
                            detector_version=_DETECTOR_VERSION,
                            policy_reason=ReasonCode.DETECTOR_UNAVAILABLE,
                        )
                    )
                    boxes = ()
            if boxes:
                findings.extend(
                    self._detect_box_findings(
                        boxes, source=source, inverse_step=inverse_step
                    )
                )

            if cancel_token is not None:
                cancel_token.raise_if_cancelled()

            config = self._visual_config()
            if config.enable_repeat:
                repeated = detect_repeated_visual_marks(
                    upright,
                    source=source,
                    ocr_boxes=boxes,
                    config=config,
                    cancel_token=cancel_token,
                )
                findings.extend(
                    self._map_finding_bbox(finding, inverse_step) for finding in repeated
                )
            if config.enable_logo:
                logos = detect_logo_candidates(
                    upright,
                    source=source,
                    config=config,
                    cancel_token=cancel_token,
                )
                findings.extend(
                    self._map_finding_bbox(finding, inverse_step) for finding in logos
                )
        finally:
            upright.close()
        return findings

    def inspect_frame(
        self,
        image_path: Path,
        *,
        source: SourceRef,
        text_context: str = "",
        original_filename: str | None = None,
        cancel_token: CancelToken | None = None,
    ) -> list[PrivacyFinding]:
        """Inspect metadata, upright-image OCR/visual marks, and optional text context."""
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        findings: list[PrivacyFinding] = []
        try:
            findings.extend(
                inspect_image_metadata(
                    image_path,
                    source=source,
                    original_filename=original_filename,
                )
            )
        except PrivacyValidationError as exc:
            findings.append(
                PrivacyFinding(
                    finding_id=f"meta_unsup_{source.source_id}",
                    source=source,
                    category=MarkCategory.UNKNOWN_MARK,
                    confidence=0.0,
                    detector_id="privacy.metadata",
                    detector_version=_DETECTOR_VERSION,
                    policy_reason=(
                        exc.reason_codes[0] if exc.reason_codes else ReasonCode.UNSUPPORTED_FORMAT
                    ),
                )
            )

        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        findings.extend(
            self._inspect_upright(
                image_path,
                source=source,
                original_filename=original_filename,
                cancel_token=cancel_token,
            )
        )

        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        if text_context:
            findings.extend(
                self._semantic_detector().detect_text_findings(
                    text_context,
                    source=source,
                    context=self._semantic_context(),
                )
            )

        return findings

    def plan_frame_sanitization(
        self,
        *,
        source: SourceRef,
        findings: Sequence[PrivacyFinding],
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        authorization: AuthorizationRecord | None = None,
        purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
        destination_id: str | None = None,
        manual_boxes: Sequence[ManualRedactionBox] = (),
        text_context: str = "",
        cancel_token: CancelToken | None = None,
    ) -> SanitizationPlan:
        """Evaluate policy over findings and construct a deterministic local sanitization plan."""
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        for box in manual_boxes:
            if box.category in {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}:
                raise PrivacyPolicyError(
                    "ManualRedactionBox cannot target PROTECTED or SECRET_BODY marks",
                    reason_codes=(ReasonCode.PROTECTED_MARK,),
                    decision=PrivacyDecision.BLOCK,
                )

        policy_eval = self.policy_engine.evaluate_findings(
            findings,
            source_classification=source_classification,
            authorization=authorization,
            purpose=purpose,
            destination_id=destination_id,
        )

        decision = policy_eval.decision
        reasons = list(policy_eval.reason_codes)

        # Conservative fail-closed guard for unavailable detectors / unsupported format
        for finding in findings:
            if finding.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE:
                decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
                if ReasonCode.DETECTOR_UNAVAILABLE not in reasons:
                    reasons.append(ReasonCode.DETECTOR_UNAVAILABLE)
            elif finding.policy_reason == ReasonCode.UNSUPPORTED_FORMAT:
                decision = _merge_decisions(decision, PrivacyDecision.REVIEW)
                if ReasonCode.UNSUPPORTED_FORMAT not in reasons:
                    reasons.append(ReasonCode.UNSUPPORTED_FORMAT)

        image_boxes: list[NormBBox] = []
        for finding in findings:
            if finding.bbox_norm is None:
                continue
            if finding.category in {
                MarkCategory.PROTECTED,
                MarkCategory.SECRET_BODY,
                MarkCategory.UNKNOWN_MARK,
            }:
                continue
            image_boxes.append(finding.bbox_norm)

        text_ops = (
            tuple(build_text_redactions(text_context, findings))
            if text_context
            else ()
        )

        return SanitizationPlan(
            job_id=source.job_id,
            source_id=source.source_id,
            frame_id=source.frame_id,
            policy_fingerprint=policy_eval.policy_fingerprint,
            decision=decision,
            reason_codes=tuple(dict.fromkeys(reasons)),
            findings=tuple(findings),
            image_redaction_boxes=tuple(image_boxes),
            manual_boxes=tuple(manual_boxes),
            text_redactions=text_ops,
            strip_metadata=True,
        )

    def prepare_frame(
        self,
        image_path: Path,
        *,
        z1_dir: Path,
        source: SourceRef,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        authorization: AuthorizationRecord | None = None,
        purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
        destination_id: str | None = None,
        manual_boxes: Sequence[ManualRedactionBox] = (),
        text_context: str = "",
        original_filename: str | None = None,
        image_format: str = "PNG",
        quality: int = 92,
        enhance_mode: EnhanceMode | str = EnhanceMode.AUTO,
        enable_deskew: bool = True,
        max_image_long_edge: int | None = None,
        upstream_transforms: Sequence[CoordinateTransformStep] = (),
        cancel_token: CancelToken | None = None,
    ) -> PreparedFrameArtifact:
        """Inspect a frame, evaluate policy plan, and freeze a sanitized Z1 artifact."""
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        findings = self.inspect_frame(
            image_path,
            source=source,
            text_context=text_context,
            original_filename=original_filename,
            cancel_token=cancel_token,
        )
        plan = self.plan_frame_sanitization(
            source=source,
            findings=findings,
            source_classification=source_classification,
            authorization=authorization,
            purpose=purpose,
            destination_id=destination_id,
            manual_boxes=manual_boxes,
            text_context=text_context,
            cancel_token=cancel_token,
        )
        self._audit(
            job_id=source.job_id,
            event_type="INSPECT",
            decision=plan.decision,
            purpose=purpose,
            destination_id=destination_id,
            reason_codes=plan.reason_codes,
        )
        if plan.decision == PrivacyDecision.BLOCK:
            raise PrivacyPolicyError(
                "Frame blocked by privacy policy; refusing Z1 outbound candidate creation",
                reason_codes=plan.reason_codes,
                decision=PrivacyDecision.BLOCK,
            )

        return sanitize_frame_to_z1(
            image_path,
            z1_dir=z1_dir,
            source=source,
            policy_fingerprint=plan.policy_fingerprint,
            image_format=image_format,
            quality=quality,
            enhance_mode=enhance_mode,
            enable_deskew=enable_deskew,
            watermark_attenuation=self._watermark_attenuation_mode(),
            max_image_long_edge=max_image_long_edge,
            manual_boxes=manual_boxes,
            upstream_transforms=upstream_transforms,
            plan=plan,
            cancel_token=cancel_token,
        )

    def _assess_frame_overlap(
        self,
        frame: FramePrepareInput,
        plan: SanitizationPlan,
    ) -> tuple[float, bool]:
        boxes: list[NormBBox] = list(plan.image_redaction_boxes)
        boxes.extend(box.bbox_norm for box in frame.manual_boxes)
        if not boxes:
            return 1.0, False
        try:
            with Image.open(frame.image_path) as raw_img:
                raw_img.load()
                exif = raw_img.getexif()
                orientation = int(exif.get(0x0112, 1)) if exif else 1
                orig_size = raw_img.size
                oriented = ImageOps.exif_transpose(raw_img)
                upright = oriented.copy() if oriented is not raw_img else raw_img.copy()
        except (UnidentifiedImageError, OSError):
            return 1.0, False
        try:
            if orientation != 1 or orig_size != upright.size:
                forward = CoordinateTransformStep(
                    transform_id="fwd_exif_step",
                    kind="exif_rotate",
                    src_size=(int(orig_size[0]), int(orig_size[1])),
                    dst_size=(int(upright.size[0]), int(upright.size[1])),
                    params={"orientation": orientation},
                )
                mapped_boxes = [transform_bbox_step(box, forward) for box in boxes]
                boxes = [box for box in mapped_boxes if box is not None]
            _, retention, triggered = assess_content_overlap(
                upright,
                boxes,
                max_body_overlap_ratio=self._visual_config().max_body_overlap_ratio,
            )
            return retention, triggered
        finally:
            upright.close()

    def prepare_job(
        self,
        *,
        job_id: str,
        frames: Sequence[FramePrepareInput],
        z1_dir: Path,
        texts: Mapping[str, str] | None = None,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        authorization: AuthorizationRecord | None = None,
        purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
        destination_id: str = "local_default",
        model_id: str = "default",
        normalized_url: str | None = None,
        image_format: str = "PNG",
        quality: int = 92,
        enhance_mode: EnhanceMode | str = EnhanceMode.AUTO,
        enable_deskew: bool = True,
        max_image_long_edge: int | None = None,
        known_canaries: Sequence[str] = (),
        cancel_token: CancelToken | None = None,
    ) -> EnginePrepareOutcome:
        """Run local inspection, Z1 sanitization, and independent candidate validation."""
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        policy_fp = self.policy_engine.policy_fingerprint
        all_findings: list[PrivacyFinding] = []
        all_reasons: list[ReasonCode] = []
        overall_decision = PrivacyDecision.ALLOW
        artifacts: list[PreparedFrameArtifact] = []
        sanitized_texts: dict[str, str] = {}
        detector_unavailable = False

        # 1. Inspect and sanitize standalone text blocks (e.g. anchors, captions)
        if texts:
            semantic_ctx = self._semantic_context()
            semantic_det = self._semantic_detector()
            for key, raw_text in texts.items():
                if cancel_token is not None:
                    cancel_token.raise_if_cancelled()
                text_source = SourceRef(job_id=job_id, source_id=f"text_{key}")
                t_findings = semantic_det.detect_text_findings(
                    raw_text,
                    source=text_source,
                    context=semantic_ctx,
                )
                all_findings.extend(t_findings)
                t_plan = self.plan_frame_sanitization(
                    source=text_source,
                    findings=t_findings,
                    source_classification=source_classification,
                    authorization=authorization,
                    purpose=purpose,
                    destination_id=destination_id,
                    text_context=raw_text,
                    cancel_token=cancel_token,
                )
                overall_decision = _merge_decisions(overall_decision, t_plan.decision)
                all_reasons.extend(t_plan.reason_codes)
                sanitized_texts[key] = sanitize_text(raw_text, t_plan.text_redactions)

        # 2. Inspect every frame first so cross-frame identity checks see the full sequence.
        frame_findings: list[list[PrivacyFinding]] = []
        for frame in frames:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            f_findings = self.inspect_frame(
                frame.image_path,
                source=frame.source,
                text_context=frame.text_context,
                original_filename=frame.original_filename,
                cancel_token=cancel_token,
            )
            frame_findings.append(f_findings)
            all_findings.extend(f_findings)
            if any(f.policy_reason == ReasonCode.DETECTOR_UNAVAILABLE for f in f_findings):
                detector_unavailable = True

        checks = getattr(self._policy_config(), "checks", None)
        if bool(getattr(checks, "visual_dynamic", True)) and len(frames) > 1:
            dynamic = verify_dynamic_frame_identities(
                [(frame.source, frame_findings[idx]) for idx, frame in enumerate(frames)]
            )
            for idx, frame in enumerate(frames):
                key = frame.source.frame_id or frame.source.source_id
                known_ids = {finding.finding_id for finding in frame_findings[idx]}
                extras = [
                    finding
                    for finding in dynamic.per_frame_findings.get(key, ())
                    if finding.finding_id not in known_ids
                ]
                if extras:
                    frame_findings[idx].extend(extras)
                    all_findings.extend(extras)

        # 3. Build the sanitization plan and Z1 artifact for each frame.
        for idx, frame in enumerate(frames):
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            f_findings = frame_findings[idx]
            plan = self.plan_frame_sanitization(
                source=frame.source,
                findings=f_findings,
                source_classification=source_classification,
                authorization=authorization,
                purpose=purpose,
                destination_id=destination_id,
                manual_boxes=frame.manual_boxes,
                text_context=frame.text_context,
                cancel_token=cancel_token,
            )
            if plan.image_redaction_boxes:
                _retention, content_loss = self._assess_frame_overlap(frame, plan)
                if content_loss:
                    overlap_finding = PrivacyFinding(
                        finding_id=f"overlap_{frame.source.source_id}_{idx:03d}",
                        source=frame.source,
                        category=MarkCategory.UNKNOWN_MARK,
                        confidence=0.9,
                        detector_id="privacy.visual.overlap",
                        detector_version=_DETECTOR_VERSION,
                        policy_reason=ReasonCode.CONTENT_LOSS,
                    )
                    f_findings.append(overlap_finding)
                    all_findings.append(overlap_finding)
                    plan = replace(
                        plan,
                        findings=plan.findings + (overlap_finding,),
                        decision=_merge_decisions(plan.decision, PrivacyDecision.REVIEW),
                        reason_codes=tuple(
                            dict.fromkeys((*plan.reason_codes, ReasonCode.CONTENT_LOSS))
                        ),
                    )
            overall_decision = _merge_decisions(overall_decision, plan.decision)
            all_reasons.extend(plan.reason_codes)

            if frame.text_context:
                text_key = frame.source.frame_id or f"frame_{idx:03d}"
                sanitized_texts[text_key] = sanitize_text(
                    frame.text_context,
                    plan.text_redactions,
                )

            if plan.decision != PrivacyDecision.BLOCK and not any(
                f.policy_reason == ReasonCode.UNSUPPORTED_FORMAT for f in f_findings
            ):
                artifact = sanitize_frame_to_z1(
                    frame.image_path,
                    z1_dir=z1_dir,
                    source=frame.source,
                    policy_fingerprint=plan.policy_fingerprint,
                    image_format=image_format,
                    quality=quality,
                    enhance_mode=enhance_mode,
                    enable_deskew=enable_deskew,
                    watermark_attenuation=self._watermark_attenuation_mode(),
                    max_image_long_edge=max_image_long_edge,
                    manual_boxes=frame.manual_boxes,
                    upstream_transforms=frame.upstream_transforms,
                    plan=plan,
                    cancel_token=cancel_token,
                )
                artifacts.append(artifact)

        self._audit(
            job_id=job_id,
            event_type="INSPECT",
            decision=overall_decision,
            purpose=purpose,
            destination_id=destination_id,
            reason_codes=tuple(dict.fromkeys(all_reasons)),
        )

        # 3. Independent candidate validation over serialized frozen outbound payload
        validation: ValidationResult | None = None
        if overall_decision != PrivacyDecision.BLOCK:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()

            candidate_envelope = {
                "job_id": job_id,
                "artifacts": [a.artifact_ref.model_dump(mode="json") for a in artifacts],
                "texts": sanitized_texts,
            }
            payload = ImmutableOutboundPayload(
                method="POST",
                normalized_url=normalized_url or f"https://local-validation.invalid/{purpose.value}",
                destination_id=destination_id,
                model_id=model_id,
                purpose=purpose,
                content_type="application/json",
                body_bytes=json.dumps(
                    candidate_envelope, sort_keys=True, separators=(",", ":")
                ).encode("utf-8"),
                job_id=job_id,
                artifact_refs=tuple(a.artifact_ref for a in artifacts),
            )
            unreadable = (
                tuple(
                    box for art in artifacts for box in art.artifact_ref.unreadable_regions
                )
                if any(
                    finding.policy_reason == ReasonCode.CONTENT_LOSS
                    for finding in all_findings
                )
                else ()
            )
            validation = self.validator.validate_candidate_request(
                payload,
                authorization=authorization,
                source_classification=source_classification,
                known_canaries=known_canaries,
                unreadable_regions=unreadable,
                detector_unavailable=detector_unavailable,
            )
            overall_decision = _merge_decisions(overall_decision, validation.decision)
            all_reasons.extend(validation.reason_codes)

            self._audit(
                job_id=job_id,
                event_type="VALIDATE",
                decision=validation.decision,
                purpose=purpose,
                destination_id=destination_id,
                request_sha256=payload.request_sha256,
                reason_codes=validation.reason_codes,
            )

        deduped_reasons = tuple(dict.fromkeys(all_reasons))
        final_state = _decision_to_job_state(overall_decision)
        return EnginePrepareOutcome(
            job_id=job_id,
            state=final_state,
            decision=overall_decision,
            reason_codes=deduped_reasons,
            policy_fingerprint=policy_fp,
            findings=tuple(all_findings),
            artifacts=tuple(artifacts),
            sanitized_texts=sanitized_texts,
            validation=validation,
        )


def load_verified_z1_artifacts(
    store: Any,
    job_id: str,
    *,
    policy_fingerprint: str,
    expected_manual_boxes_sha256: str | None = None,
) -> dict[str, PreparedFrameArtifact]:
    """Load verified Z1 artifacts bound to the policy fingerprint and manual boxes."""
    from video_scribe.privacy.metadata import verify_image_metadata_clean
    from video_scribe.schemas.privacy import SanitizedArtifactRef

    expected_manual = (
        str(expected_manual_boxes_sha256) if expected_manual_boxes_sha256 is not None else None
    )
    empty_manual_sha = compute_manual_boxes_sha256(())
    if not hasattr(store, "list_privacy_artifact_refs"):
        return {}
    work_root = Path(store.work_dir).resolve()
    verified: dict[str, PreparedFrameArtifact] = {}
    for row in store.list_privacy_artifact_refs(job_id):
        if str(row.get("zone") or "") != "Z1":
            continue
        frame_id = str(row.get("frame_id") or "")
        if not frame_id or str(row.get("policy_fingerprint") or "") != policy_fingerprint:
            continue
        stored_manual = str(row.get("manual_boxes_sha256") or "").strip() or empty_manual_sha
        if expected_manual is not None and stored_manual != expected_manual:
            continue
        rel_path = str(row.get("rel_path") or "").strip()
        if not rel_path:
            continue
        try:
            candidate = (work_root / rel_path).resolve()
            candidate.relative_to(work_root)
        except (OSError, ValueError):
            continue
        if not candidate.is_file():
            continue
        try:
            frozen_bytes = candidate.read_bytes()
        except OSError:
            continue
        expected_sha = str(row.get("sha256") or "")
        if hashlib.sha256(frozen_bytes).hexdigest() != expected_sha:
            continue
        if len(frozen_bytes) != int(row.get("size_bytes") or -1):
            continue
        if verify_image_metadata_clean(frozen_bytes):
            continue
        raw_regions = row.get("unreadable_regions")
        if raw_regions is None:
            raw_regions = row.get("unreadable_regions_json")
        if isinstance(raw_regions, str):
            try:
                raw_regions = json.loads(raw_regions) if raw_regions.strip() else ()
            except ValueError:
                raw_regions = ()
        unreadable_regions: list[NormBBox] = []
        for item in raw_regions or ():
            try:
                if isinstance(item, NormBBox):
                    unreadable_regions.append(item)
                elif isinstance(item, (list, tuple)) and len(item) == 4:
                    unreadable_regions.append(
                        NormBBox(
                            x1=float(item[0]),
                            y1=float(item[1]),
                            x2=float(item[2]),
                            y2=float(item[3]),
                        )
                    )
                elif isinstance(item, dict):
                    unreadable_regions.append(NormBBox(**item))
            except Exception:
                continue
        try:
            ref = SanitizedArtifactRef(
                artifact_id=str(row["artifact_id"]),
                source_id=str(row["source_id"]),
                frame_id=frame_id,
                content_type=str(row["content_type"]),
                sha256=expected_sha,
                size_bytes=len(frozen_bytes),
                policy_fingerprint=policy_fingerprint,
                transform_id=row.get("transform_id"),
                unreadable_regions=tuple(unreadable_regions),
            )
        except Exception:
            continue
        verified[frame_id] = PreparedFrameArtifact(
            artifact_ref=ref,
            output_path=candidate,
            frozen_bytes=frozen_bytes,
        )
    return verified
