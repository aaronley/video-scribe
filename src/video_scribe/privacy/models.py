"""Internal privacy-domain value objects, exceptions, canonical hashing, and protocols.

Cross-module SSOT contracts live in ``video_scribe.schemas.privacy``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from video_scribe.schemas.document_ir import DocumentBlock, NormBBox
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    CoordinateTransformStep,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyJobState,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
    ValidationResult,
)


class PrivacyError(RuntimeError):
    """Base exception for all Privacy Shield policy, validation, and egress failures."""

    def __init__(
        self,
        message: str,
        *,
        reason_codes: Sequence[ReasonCode] = (),
        decision: PrivacyDecision | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_codes: tuple[ReasonCode, ...] = tuple(reason_codes)
        self.decision: PrivacyDecision | None = decision


class PrivacyPolicyError(PrivacyError):
    """Raised when policy, org-lock, authorization, or mode rules deny an operation."""


class PrivacyGatewayError(PrivacyError):
    """Raised when the unified egress gateway rejects or cannot verify an outbound request."""


class PrivacyValidationError(PrivacyError):
    """Raised when independent candidate validation rejects or cannot verify a payload."""


class PrivacyKeystoreError(PrivacyError):
    """Raised when LocalKeyProvider cannot access or persist secure key material."""


def compute_outbound_request_sha256(
    *,
    method: str,
    normalized_url: str,
    destination_id: str,
    model_id: str,
    purpose: RequestPurpose | str,
    content_type: str,
    body_bytes: bytes,
) -> str:
    """Compute the deterministic canonical SHA-256 digest bound to an ApprovedRequest."""
    purpose_val = purpose.value if isinstance(purpose, RequestPurpose) else str(purpose)
    body_sha256 = hashlib.sha256(body_bytes).hexdigest()
    envelope = {
        "body_sha256": body_sha256,
        "content_type": content_type.strip().lower(),
        "destination_id": destination_id,
        "method": method.strip().upper(),
        "model_id": model_id,
        "normalized_url": normalized_url,
        "purpose": purpose_val,
    }
    canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ImmutableOutboundPayload:
    """Frozen outbound request bytes serialized once prior to validation and signing."""

    method: str
    normalized_url: str
    destination_id: str
    model_id: str
    purpose: RequestPurpose
    content_type: str
    body_bytes: bytes
    job_id: str = ""
    artifact_refs: tuple[SanitizedArtifactRef, ...] = ()

    @property
    def request_sha256(self) -> str:
        return compute_outbound_request_sha256(
            method=self.method,
            normalized_url=self.normalized_url,
            destination_id=self.destination_id,
            model_id=self.model_id,
            purpose=self.purpose,
            content_type=self.content_type,
            body_bytes=self.body_bytes,
        )


@dataclass(frozen=True, slots=True)
class ManualRedactionBox:
    """User-drawn manual redaction region for authorized non-protected mark categories."""

    bbox_norm: NormBBox
    category: MarkCategory = MarkCategory.VIS_TEXT
    frame_id: str | None = None
    label: str = ""

    def __post_init__(self) -> None:
        if self.category in {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}:
            raise ValueError(
                "ManualRedactionBox cannot target PROTECTED or SECRET_BODY categories"
            )
        if len(self.label) > 120:
            raise ValueError("ManualRedactionBox label must be at most 120 characters")


def compute_manual_boxes_sha256(boxes: Sequence[ManualRedactionBox]) -> str:
    """Compute a deterministic canonical SHA-256 digest over manual redaction boxes."""
    canonical_items = sorted(
        (
            box.frame_id or "",
            box.category.value,
            round(float(box.bbox_norm.x1), 6),
            round(float(box.bbox_norm.y1), 6),
            round(float(box.bbox_norm.x2), 6),
            round(float(box.bbox_norm.y2), 6),
        )
        for box in boxes
    )
    encoded = json.dumps(canonical_items, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class OverlapAssessment:
    """Foreground ink/text overlap telemetry for a single Z1 redaction rectangle."""

    bbox_norm: NormBBox
    overlap_ratio: float
    overlaps_body: bool
    affected_ink_ratio: float


@dataclass(frozen=True, slots=True)
class VisualDetectionConfig:
    """Local visual detector configuration (OpenCV/NumPy/Pillow, zero network)."""

    enable_repeat: bool = True
    enable_logo: bool = True
    enable_dynamic: bool = True
    logo_template_paths: tuple[str, ...] = ()
    min_repeat_tiles: int = 3
    logo_match_threshold: float = 0.78
    max_body_overlap_ratio: float = 0.25
    low_confidence_threshold: float = 0.75


@dataclass(frozen=True, slots=True)
class VisualInspectionReport:
    """Aggregated local visual inspection report for one frame."""

    findings: tuple[PrivacyFinding, ...] = ()
    overlaps: tuple[OverlapAssessment, ...] = ()
    body_retention_estimate: float = 1.0
    detector_unavailable: bool = False


@dataclass(frozen=True, slots=True)
class DynamicFrameCheckResult:
    """Per-frame dynamic identity verification result across a candidate frame sequence."""

    per_frame_findings: dict[str, tuple[PrivacyFinding, ...]] = field(default_factory=dict)
    dynamic_frame_ids: tuple[str, ...] = ()
    frame_identities_changed: bool = False


@dataclass(frozen=True, slots=True)
class FigureCropInspectionResult:
    """Re-classification and PR-009 uncertainty check for a cropped Z1 figure asset."""

    safe_to_emit: bool
    redaction_uncertain: bool
    projected_unreadable_regions: tuple[NormBBox, ...] = ()
    findings: tuple[PrivacyFinding, ...] = ()
    reason_codes: tuple[ReasonCode, ...] = ()


@dataclass(frozen=True, slots=True)
class TextRedactionOp:
    """Deterministic text span replacement operation."""

    start: int
    end: int
    category: MarkCategory
    replacement: str

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError("TextRedactionOp requires 0 <= start <= end")


@dataclass(frozen=True, slots=True)
class SanitizationPlan:
    """Typed local sanitization plan for a single source/frame."""

    job_id: str
    source_id: str
    frame_id: str | None
    policy_fingerprint: str
    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...] = ()
    findings: tuple[PrivacyFinding, ...] = ()
    image_redaction_boxes: tuple[NormBBox, ...] = ()
    manual_boxes: tuple[ManualRedactionBox, ...] = ()
    text_redactions: tuple[TextRedactionOp, ...] = ()
    strip_metadata: bool = True
    unreadable_regions: tuple[NormBBox, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparedFrameArtifact:
    """Z1 sanitized candidate artifact with frozen bytes and coordinate transform chain."""

    artifact_ref: SanitizedArtifactRef
    output_path: Path
    frozen_bytes: bytes
    transform_chain: tuple[CoordinateTransformStep, ...] = ()
    findings: tuple[PrivacyFinding, ...] = ()
    plan: SanitizationPlan | None = None


@dataclass(frozen=True, slots=True)
class EnginePrepareOutcome:
    """Result of local PrivacyEngine inspection, sanitization, and independent validation."""

    job_id: str
    state: PrivacyJobState
    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]
    policy_fingerprint: str
    findings: tuple[PrivacyFinding, ...] = ()
    artifacts: tuple[PreparedFrameArtifact, ...] = ()
    sanitized_texts: dict[str, str] = field(default_factory=dict)
    validation: ValidationResult | None = None


@dataclass(frozen=True, slots=True)
class PrivacyContext:
    """Privacy dimensions bound into recognition/batch/ASR/revision cache fingerprints."""

    enabled: bool
    mode: PrivacyMode
    policy_fingerprint: str
    authorization_id: str = ""
    destination_id: str = ""
    mapping_scope: str = "job"
    artifact_hashes: tuple[str, ...] = ()
    pseudonymization_enabled: bool = False
    mapping_epoch: str = ""

    def to_fingerprint_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "enabled": bool(self.enabled),
            "mode": self.mode.value,
            "policy_fingerprint": self.policy_fingerprint,
            "authorization_id": self.authorization_id,
            "destination_id": self.destination_id,
            "mapping_scope": self.mapping_scope,
            "artifact_hashes": list(self.artifact_hashes),
        }
        if self.pseudonymization_enabled or self.mapping_epoch:
            payload["pseudonymization_enabled"] = bool(self.pseudonymization_enabled)
            payload["mapping_epoch"] = self.mapping_epoch
        return payload


@dataclass(frozen=True, slots=True)
class PlaceholderValidationReport:
    """Cloud response placeholder integrity & anomaly check result (P3 / T17)."""

    valid: bool
    unknown_placeholders: tuple[str, ...] = ()
    malformed_placeholders: tuple[str, ...] = ()
    malformed_escapes: tuple[str, ...] = ()
    missing_placeholders: tuple[str, ...] = ()
    ambiguous_block_ids: tuple[str, ...] = ()
    title_anomalies: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AuthorizedFigureCrop:
    """Z1-bound minimal figure crop approved to supplement structured text projection."""

    frame_id: str
    bbox_norm: NormBBox
    z1_artifact: PreparedFrameArtifact
    crop_bytes: bytes
    crop_sha256: str
    content_type: str
    redaction_uncertain: bool = False


@dataclass(frozen=True, slots=True)
class StructuredProjectionResult:
    """Structured text/table/code/equation minimal projection + optional Z1 figure crops."""

    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]
    policy_fingerprint: str
    projected_blocks: tuple[DocumentBlock, ...] = ()
    authorized_crops: tuple[AuthorizedFigureCrop, ...] = ()
    findings: tuple[PrivacyFinding, ...] = ()
    body_retention_ratio: float = 1.0
    mapping_epoch: str = ""


@dataclass(frozen=True, slots=True)
class SubtitleSanitizationResult:
    """Local subtitle/ASR semantic sanitization outcome (P3 / T09)."""

    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]
    cues: tuple[Any, ...] = ()
    findings: tuple[PrivacyFinding, ...] = ()
    redacted_count: int = 0


@dataclass(frozen=True, slots=True)
class DocumentAdapterResult:
    """Read-only MIT/BSD native document security inspection & whitelist projection."""

    source_format: str
    blocks: tuple[DocumentBlock, ...] = ()
    findings: tuple[PrivacyFinding, ...] = ()
    decision: PrivacyDecision = PrivacyDecision.LOCAL_ONLY
    reason_codes: tuple[ReasonCode, ...] = ()
    metadata_summary: dict[str, str] = field(default_factory=dict)
    hidden_content_types: tuple[str, ...] = ()
    detector_unavailable: bool = False


@dataclass(frozen=True, slots=True)
class PolicyEvaluation:
    """Result of policy decision evaluation for findings + source classification + auth."""

    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]
    policy_fingerprint: str


@runtime_checkable
class PolicyEvaluatorProtocol(Protocol):
    @property
    def policy_fingerprint(self) -> str: ...

    def evaluate_findings(
        self,
        findings: Sequence[PrivacyFinding],
        *,
        source_classification: SourceClassification,
        authorization: AuthorizationRecord | None = None,
        purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
        destination_id: str | None = None,
    ) -> PolicyEvaluation: ...


@runtime_checkable
class CandidateValidatorProtocol(Protocol):
    def validate_candidate_request(
        self,
        payload: ImmutableOutboundPayload,
        *,
        authorization: AuthorizationRecord | None = None,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        known_canaries: Sequence[str] = (),
        unreadable_regions: Sequence[NormBBox] = (),
        detector_unavailable: bool = False,
    ) -> ValidationResult: ...


@runtime_checkable
class AuditSinkProtocol(Protocol):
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
    ) -> str: ...
