"""Cross-module Pydantic v2 Privacy Shield contracts (Phase 15 frozen SSOT)."""

from __future__ import annotations

import ipaddress
import math
import re
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_scribe.schemas.document_ir import BlockType, NormBBox, PrivacyViewMetadata

_HEX64_PATTERN = r"^[0-9a-f]{64}$"
_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_HEX_LITERAL_RE = re.compile(r"^0x[0-9a-f]+$")


def _validate_opaque_id(value: str, field_name: str) -> str:
    if not _OPAQUE_ID_RE.fullmatch(value) or ".." in value:
        raise ValueError(
            f"{field_name} must be an opaque identifier without paths, separators, or traversal"
        )
    return value


def _validate_non_whitespace(value: str, field_name: str) -> str:
    if not value.strip():
        raise ValueError(f"{field_name} must not be empty or whitespace")
    return value


def _parse_iso_utc_timestamp(value: str, field_name: str) -> datetime:
    text = value.strip()
    if not text or ("T" not in text and " " not in text):
        raise ValueError(f"{field_name} must be a valid timezone-aware ISO-8601 UTC timestamp")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            f"{field_name} must be a valid timezone-aware ISO-8601 UTC timestamp"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} must include an explicit UTC timezone offset or 'Z'")
    return parsed


_MAX_CELL_LEN = 1024
_MAX_HEADER_LEN = 512
_MAX_SYMBOL_KEY_LEN = 64
_MAX_SYMBOL_VAL_LEN = 512
_MAX_SYMBOL_COUNT = 64
_MAX_CHART_NODE_LEN = 256
_MAX_CHART_LABEL_LEN = 128

_TASK_KIND_ALLOWED_CHANGE_KINDS: dict[str, frozenset[str]] = {
    "layout_polish": frozenset({"layout_normalize"}),
    "ocr_repair": frozenset({"ocr_text_suggestion"}),
    "table_rebuild": frozenset({"table_structure_fix"}),
    "equation_explain": frozenset({"equation_explanation"}),
    "summarize_translate": frozenset({"summary_or_translation"}),
    "chart_rebuild": frozenset({"chart_description"}),
}
_MODEL_DERIVED_CHANGE_KINDS: frozenset[str] = frozenset(
    {"equation_explanation", "summary_or_translation", "chart_description"}
)


def _validate_canonical_host(host: str) -> str:
    if not host or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in host):
        raise ValueError("host must be non-empty and free of whitespace or control characters")
    if any(ch in host for ch in ("@", "/", "\\", "?", "#", "%", "[", "]")):
        raise ValueError(
            "host must not contain userinfo, path, query, fragment, brackets, or percent-encoding"
        )
    if ":" in host:
        try:
            addr = ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ValueError("host must not include a port or malformed IPv6 address") from exc
        if host != addr.compressed:
            raise ValueError("IPv6 host must be canonical unbracketed compressed lowercase")
        return addr.compressed
    lowered = host.lower()
    if lowered != host:
        raise ValueError("host must be lowercase canonical")
    try:
        ipv4 = ipaddress.IPv4Address(lowered)
        if lowered != str(ipv4):
            raise ValueError("IPv4 host must be canonical")
        return lowered
    except ValueError:
        pass
    if lowered.endswith(".") or len(lowered) > 253:
        raise ValueError("host must not have a trailing dot or exceed 253 characters")
    labels = lowered.split(".")
    if not all(_DNS_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError("host must be a valid canonical lowercase hostname or IP address")
    last_label = labels[-1]
    if last_label.isdigit() or _HEX_LITERAL_RE.fullmatch(last_label):
        raise ValueError("host must not be an obfuscated or invalid IPv4 literal")
    return lowered


def _validate_path_prefix(path_prefix: str) -> str:
    if not path_prefix.startswith("/"):
        raise ValueError("path_prefix must start with '/'")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in path_prefix):
        raise ValueError("path_prefix must not contain whitespace or control characters")
    if any(ch in path_prefix for ch in ("?", "#", "\\", "%")):
        raise ValueError("path_prefix must not contain query, fragment, backslash, or encoding")
    if "//" in path_prefix:
        raise ValueError("path_prefix must not contain empty/double path segments")
    segments = path_prefix.split("/")
    if any(seg in (".", "..") for seg in segments):
        raise ValueError("path_prefix must not contain dot traversal segments")
    return path_prefix


class PrivacyMode(StrEnum):
    STANDARD = "standard"
    STRICT = "strict"
    OFFLINE = "offline"


class PrivacyDecision(StrEnum):
    ALLOW = "ALLOW"
    REVIEW = "REVIEW"
    LOCAL_ONLY = "LOCAL_ONLY"
    BLOCK = "BLOCK"


class PrivacyJobState(StrEnum):
    NEW = "NEW"
    CLASSIFIED = "CLASSIFIED"
    LOCAL_PREPARING = "LOCAL_PREPARING"
    CANDIDATE_READY = "CANDIDATE_READY"
    VALIDATING = "VALIDATING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    LOCAL_ONLY = "LOCAL_ONLY"
    BLOCKED = "BLOCKED"
    APPROVED = "APPROVED"
    DISPATCHING = "DISPATCHING"
    RESPONSE_COMMITTED = "RESPONSE_COMMITTED"
    LOCAL_RECONSTRUCTION = "LOCAL_RECONSTRUCTION"
    COMPLETE = "COMPLETE"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class SourceClassification(StrEnum):
    PUBLIC = "public"
    INTERNAL_AUTHORIZED = "internal_authorized"
    CONFIDENTIAL_RESTRICTED = "confidential_restricted"
    PROTECTED_THIRD_PARTY = "protected_third_party"
    SECRET_BODY = "secret_body"
    UNKNOWN = "unknown"


class MarkCategory(StrEnum):
    VIS_TEXT = "VIS_TEXT"
    VIS_REPEAT = "VIS_REPEAT"
    VIS_LOGO = "VIS_LOGO"
    VIS_DYNAMIC = "VIS_DYNAMIC"
    DOC_METADATA = "DOC_METADATA"
    IMG_METADATA = "IMG_METADATA"
    HIDDEN_CONTENT = "HIDDEN_CONTENT"
    TEXT_ENTITY = "TEXT_ENTITY"
    CODE_ID = "CODE_ID"
    AUDIO_ENTITY = "AUDIO_ENTITY"
    PROTECTED = "PROTECTED"
    UNKNOWN_MARK = "UNKNOWN_MARK"
    SECRET_BODY = "SECRET_BODY"


class ReasonCode(StrEnum):
    AUTHORIZATION_MISSING = "AUTHORIZATION_MISSING"
    SOURCE_CLASSIFICATION_UNKNOWN = "SOURCE_CLASSIFICATION_UNKNOWN"
    PROTECTED_MARK = "PROTECTED_MARK"
    UNKNOWN_MARK_RISK = "UNKNOWN_MARK_RISK"
    SECRET_BODY = "SECRET_BODY"
    CREDENTIAL_DETECTED = "CREDENTIAL_DETECTED"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    DETECTOR_UNAVAILABLE = "DETECTOR_UNAVAILABLE"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    CONTENT_LOSS = "CONTENT_LOSS"
    RESIDUAL_SENSITIVE_CONTENT = "RESIDUAL_SENSITIVE_CONTENT"
    UNAPPROVED_DESTINATION = "UNAPPROVED_DESTINATION"
    OFFLINE_MODE = "OFFLINE_MODE"
    STALE_POLICY = "STALE_POLICY"
    PAYLOAD_MISMATCH = "PAYLOAD_MISMATCH"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    AUTHORIZATION_REVOKED = "AUTHORIZATION_REVOKED"
    JOB_CANCELLED = "JOB_CANCELLED"
    UNVALIDATED_CONTEXT = "UNVALIDATED_CONTEXT"
    NETWORK_POLICY_VIOLATION = "NETWORK_POLICY_VIOLATION"
    UNKNOWN_REQUEST_OUTCOME = "UNKNOWN_REQUEST_OUTCOME"
    # Phase 15.5 (H-ADR-02 / H-ADR-09 / H-ADR-10 / H-ADR-13..15)
    IMPLICIT_SIGNAL_DETECTED = "IMPLICIT_SIGNAL_DETECTED"
    IMPLICIT_SIGNAL_INCONCLUSIVE = "IMPLICIT_SIGNAL_INCONCLUSIVE"
    PROVENANCE_CREDENTIAL_INVALID = "PROVENANCE_CREDENTIAL_INVALID"
    PROVENANCE_CREDENTIAL_UNVERIFIED = "PROVENANCE_CREDENTIAL_UNVERIFIED"
    RESTORATION_FIDELITY_FAILED = "RESTORATION_FIDELITY_FAILED"
    AUTHORIZED_SOURCE_MISSING = "AUTHORIZED_SOURCE_MISSING"
    MEDIA_FORBIDDEN_IN_PROFILE = "MEDIA_FORBIDDEN_IN_PROFILE"
    PROFILE_DOWNGRADE_FORBIDDEN = "PROFILE_DOWNGRADE_FORBIDDEN"
    DISCLOSURE_BUDGET_EXCEEDED = "DISCLOSURE_BUDGET_EXCEEDED"
    UNTRUSTED_RESPONSE_REJECTED = "UNTRUSTED_RESPONSE_REJECTED"


class SupportStatus(StrEnum):
    """Explicit detector/parser capability state (H-ADR-04 / H-ADR-09)."""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNAVAILABLE = "unavailable"
    ERROR = "error"
    NOT_APPLICABLE = "not_applicable"


class ObservationStatus(StrEnum):
    """Explicit observation result; NOT_DETECTED never implies ABSENT."""

    DETECTED = "detected"
    NOT_DETECTED = "not_detected"
    INCONCLUSIVE = "inconclusive"


class C2paVerificationStatus(StrEnum):
    """Offline C2PA / Content Credentials verification state (H-ADR-12)."""

    PRESENT_VALID = "present_valid"
    PRESENT_INVALID = "present_invalid"
    PRESENT_UNVERIFIED = "present_unverified"
    ABSENT = "absent"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


class ImplicitSignalCategory(StrEnum):
    """H6 implicit visual signal & imaging defect taxonomy (H-ADR-09)."""

    NATURAL_SENSOR_NOISE = "natural_sensor_noise"
    COMPRESSION_ARTIFACT = "compression_artifact"
    ORDINARY_MOIRE_OR_LIGHTING = "ordinary_moire_or_lighting"
    AUTHORIZED_OWN_DECORATIVE_MARK = "authorized_own_decorative_mark"
    FILE_HIDDEN_METADATA = "file_hidden_metadata"
    C2PA_CREDENTIAL = "c2pa_credential"
    PUBLIC_STEG_CANDIDATE = "public_steg_candidate"
    UNKNOWN_IMPLICIT_SIGNAL = "unknown_implicit_signal"
    SUSPECTED_PROTECTED_OR_TRACING = "suspected_protected_or_tracing"


class EvidenceCoverageStatus(StrEnum):
    """Independent validation coverage completeness (H-ADR-02 / FR-01)."""

    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"


class ProcessingProfile(StrEnum):
    """H7 orthogonal processing profile (A/B/C/D) — sole writable SSOT (H-ADR-13 / FR-06)."""

    SANITIZED_MEDIA = "sanitized_media"  # Profile A
    STRUCTURED_ONLY = "structured_only"  # Profile B
    TASK_MINIMAL = "task_minimal"  # Profile C
    LOCAL_ONLY = "local_only"  # Profile D


class PayloadProfile(StrEnum):
    """Strictly derived read-only Z1 candidate payload profile (H-ADR-13 / FR-06)."""

    SANITIZED_MEDIA = "sanitized_media"
    STRUCTURED_ONLY = "structured_only"
    TASK_MINIMAL = "task_minimal"
    LOCAL_ONLY_NO_EGRESS = "local_only_no_egress"


class TaskKind(StrEnum):
    """Allowlisted H7 structured task kinds (H-ADR-14)."""

    LAYOUT_POLISH = "layout_polish"
    OCR_REPAIR = "ocr_repair"
    TABLE_REBUILD = "table_rebuild"
    EQUATION_EXPLAIN = "equation_explain"
    SUMMARIZE_TRANSLATE = "summarize_translate"
    CHART_REBUILD = "chart_rebuild"


def derive_payload_profile(
    mode: PrivacyMode,
    processing_profile: ProcessingProfile,
) -> PayloadProfile:
    """Derive the read-only ``PayloadProfile`` deterministically from SSOT mode + profile."""
    if mode == PrivacyMode.OFFLINE or processing_profile == ProcessingProfile.LOCAL_ONLY:
        return PayloadProfile.LOCAL_ONLY_NO_EGRESS
    if processing_profile == ProcessingProfile.TASK_MINIMAL:
        return PayloadProfile.TASK_MINIMAL
    if processing_profile == ProcessingProfile.STRUCTURED_ONLY:
        return PayloadProfile.STRUCTURED_ONLY
    return PayloadProfile.SANITIZED_MEDIA


class DestinationTrustClass(StrEnum):
    LOCAL_TRUSTED_RUNTIME = "local_trusted_runtime"
    LOOPBACK_UNVERIFIED = "loopback_unverified"
    APPROVED_CLOUD = "approved_cloud"
    UNAPPROVED_EXTERNAL = "unapproved_external"


class RequestPurpose(StrEnum):
    RECOGNIZE_BATCH = "recognize_batch"
    BOUNDARY_ARBITER = "boundary_arbiter"
    BLOCK_REVISION = "block_revision"
    AUDIO_ASR = "audio_asr"
    ENDPOINT_PROBE = "endpoint_probe"
    MCP_RESOURCE_READ = "mcp_resource_read"


class ApprovalDispatchState(StrEnum):
    ISSUED = "ISSUED"
    DISPATCHING = "DISPATCHING"
    COMMITTED = "COMMITTED"
    UNKNOWN_REQUEST_OUTCOME = "UNKNOWN_REQUEST_OUTCOME"
    DENIED = "DENIED"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


class IdentityTrustTier(StrEnum):
    """Explicit H5-02 identity trust level for authorization & governance records."""

    LOCAL_SELF_ATTESTED = "local_self_attested"
    ORG_POLICY_LOCKED = "org_policy_locked"


class VendorGovernanceMetadata(BaseModel):
    """Explicit H5-05 vendor trust metadata; unverified properties default to UNKNOWN."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    runtime_location: Literal["local", "self_hosted", "cloud", "unknown"] = "unknown"
    data_retention_policy: str = Field(default="UNKNOWN", min_length=1, max_length=128)
    training_opt_out: Literal["yes", "no", "unknown"] = "unknown"
    data_residency_region: str = Field(default="UNKNOWN", min_length=1, max_length=64)
    contract_reviewed_at_utc: str | None = None

    @field_validator("data_retention_policy", "data_residency_region")
    @classmethod
    def _check_non_blank_governance_text(cls, value: str) -> str:
        return _validate_non_whitespace(value, "vendor_governance field")

    @field_validator("contract_reviewed_at_utc")
    @classmethod
    def _check_reviewed_at_utc(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _parse_iso_utc_timestamp(value, "contract_reviewed_at_utc")
        return value

    @property
    def is_verified(self) -> bool:
        return (
            self.runtime_location != "unknown"
            and self.training_opt_out != "unknown"
            and self.data_retention_policy.strip().upper() != "UNKNOWN"
            and self.data_residency_region.strip().upper() != "UNKNOWN"
            and self.contract_reviewed_at_utc is not None
        )


class ApprovedDestination(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    destination_id: str = Field(min_length=1)
    trust_class: DestinationTrustClass
    scheme: Literal["http", "https"]
    host: str = Field(min_length=1)
    port: int | None = Field(default=None, ge=1, le=65535)
    path_prefix: str = "/"
    allowed_models: tuple[str, ...] = ()
    allowed_purposes: tuple[RequestPurpose, ...] = ()
    require_tls: bool = True
    vendor_governance: VendorGovernanceMetadata = Field(
        default_factory=VendorGovernanceMetadata
    )

    @model_validator(mode="after")
    def _validate_endpoint_invariants(self) -> ApprovedDestination:
        if self.trust_class == DestinationTrustClass.APPROVED_CLOUD and not self.require_tls:
            raise ValueError("APPROVED_CLOUD destinations must enforce require_tls=True")
        if self.require_tls and self.scheme != "https":
            raise ValueError("require_tls=True requires scheme='https'")
        _validate_canonical_host(self.host)
        _validate_path_prefix(self.path_prefix)
        return self


class SourceRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)  # Opaque ID; must not contain raw local paths/filenames
    frame_id: str | None = None
    page_index: int | None = Field(default=None, ge=0)
    timestamp_ms: int | None = Field(default=None, ge=0)
    transform_id: str | None = None

    @field_validator("source_id")
    @classmethod
    def _check_source_id(cls, value: str) -> str:
        return _validate_opaque_id(value, "source_id")


class CoordinateTransformStep(BaseModel):
    """Deterministic coordinate transform step across EXIF/dewarp/ROI/deskew/resize/crop."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transform_id: str = Field(min_length=1)
    parent_transform_id: str | None = None
    kind: Literal[
        "exif_rotate",
        "dewarp_homography",
        "roi_crop",
        "enhance_deskew",
        "resize",
        "figure_crop",
    ]
    src_size: tuple[int, int]
    dst_size: tuple[int, int]
    matrix: tuple[float, ...] | None = None  # 3x3 (9 floats) or 2x3 (6 floats)
    params: dict[str, float | int | str | list[float]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_geometry(self) -> CoordinateTransformStep:
        if self.src_size[0] <= 0 or self.src_size[1] <= 0:
            raise ValueError("src_size dimensions must be positive")
        if self.dst_size[0] <= 0 or self.dst_size[1] <= 0:
            raise ValueError("dst_size dimensions must be positive")
        if self.matrix is not None:
            if len(self.matrix) not in (6, 9):
                raise ValueError(
                    "matrix must have 6 floats (2x3 affine) or 9 floats (3x3 homography)"
                )
            if not all(math.isfinite(v) for v in self.matrix):
                raise ValueError("matrix entries must be finite floats")
        return self


class PrivacyFinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    finding_id: str = Field(min_length=1)
    source: SourceRef
    category: MarkCategory
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    detector_id: str = Field(min_length=1)
    detector_version: str = Field(min_length=1)
    bbox_norm: NormBBox | None = None  # Reuses existing xyxy [0, 1] contract
    text_span: tuple[int, int] | None = None
    policy_reason: ReasonCode | None = None
    evidence_ref_id: str | None = None  # Local Z0 restricted ref; never raw secret plaintext
    evidence_id: str | None = None  # Optional link to DetectionEvidence.evidence_id (H-ADR-04)

    @field_validator("evidence_id")
    @classmethod
    def _check_evidence_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_opaque_id(value, "evidence_id")

    @model_validator(mode="after")
    def _validate_span(self) -> PrivacyFinding:
        if self.text_span is not None:
            start, end = self.text_span
            if start < 0 or end < start:
                raise ValueError("text_span requires 0 <= start <= end")
        return self


class SanitizedArtifactRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    artifact_id: str = Field(min_length=1)  # Opaque local ID
    source_id: str = Field(min_length=1)
    frame_id: str | None = None
    content_type: str = Field(min_length=1)
    sha256: str = Field(pattern=_HEX64_PATTERN)
    size_bytes: int = Field(ge=0)
    policy_fingerprint: str = Field(min_length=1)
    transform_id: str | None = None
    unreadable_regions: tuple[NormBBox, ...] = ()

    @field_validator("artifact_id")
    @classmethod
    def _check_artifact_id(cls, value: str) -> str:
        return _validate_opaque_id(value, "artifact_id")

    @field_validator("source_id")
    @classmethod
    def _check_source_id(cls, value: str) -> str:
        return _validate_opaque_id(value, "source_id")


class AuthorizationRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    authorization_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    source_classification: SourceClassification
    grantor_role: Literal["owner", "org_admin", "user_confirmed"]
    allowed_categories: tuple[MarkCategory, ...] = ()
    allowed_purposes: tuple[RequestPurpose, ...] = ()
    allowed_destination_ids: tuple[str, ...] = ()
    issued_at_utc: str = Field(min_length=1)
    expires_at_utc: str = Field(min_length=1)
    revoked_at_utc: str | None = None

    @model_validator(mode="after")
    def _validate_grantor_authority(self) -> AuthorizationRecord:
        restricted = {
            SourceClassification.UNKNOWN,
            SourceClassification.PROTECTED_THIRD_PARTY,
            SourceClassification.SECRET_BODY,
        }
        if self.grantor_role == "user_confirmed" and self.source_classification in restricted:
            raise ValueError(
                "user_confirmed cannot authorize UNKNOWN, PROTECTED_THIRD_PARTY, "
                "or SECRET_BODY sources"
            )
        if self.grantor_role == "user_confirmed" and (
            MarkCategory.PROTECTED in self.allowed_categories
            or MarkCategory.SECRET_BODY in self.allowed_categories
        ):
            raise ValueError(
                "user_confirmed cannot grant authorization for PROTECTED or SECRET_BODY marks"
            )
        return self


class ValidationEvidence(BaseModel):
    """Independent validation provenance bound to a frozen wire envelope (H-ADR-02 / FR-01)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_sha256: str = Field(pattern=_HEX64_PATTERN)
    artifact_digests: tuple[str, ...] = ()
    validation_profile: str = Field(min_length=1, max_length=128)
    validator_versions: tuple[str, ...] = Field(min_length=1)
    model_digests: tuple[str, ...] = ()
    decision: PrivacyDecision
    coverage_status: EvidenceCoverageStatus
    approval_scope: str | None = None
    expires_at_utc: str = Field(min_length=1)
    processing_profile: ProcessingProfile | None = None
    payload_profile: PayloadProfile | None = None
    issuer_mac_hex: str | None = Field(default=None, pattern=_HEX64_PATTERN)

    @field_validator("artifact_digests", "model_digests")
    @classmethod
    def _check_hex64_tuple(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for item in values:
            if not re.fullmatch(_HEX64_PATTERN, item):
                raise ValueError("digest entries must be lowercase 64-char SHA-256 hex")
        return values

    @field_validator("validation_profile")
    @classmethod
    def _check_validation_profile(cls, value: str) -> str:
        return _validate_non_whitespace(value, "validation_profile")

    @field_validator("validator_versions")
    @classmethod
    def _check_validator_versions(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for item in values:
            _validate_non_whitespace(item, "validator_versions entry")
        return values

    @field_validator("approval_scope")
    @classmethod
    def _check_approval_scope(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_whitespace(value, "approval_scope")

    @field_validator("expires_at_utc")
    @classmethod
    def _check_expires_at_utc(cls, value: str) -> str:
        _parse_iso_utc_timestamp(value, "expires_at_utc")
        return value

    @model_validator(mode="after")
    def _enforce_fr01_coverage_and_profile_invariants(self) -> ValidationEvidence:
        if (
            self.coverage_status != EvidenceCoverageStatus.COMPLETE
            and self.decision == PrivacyDecision.ALLOW
        ):
            raise ValueError(
                "ValidationEvidence with incomplete or unknown coverage cannot emit ALLOW (FR-01)"
            )
        if (
            self.processing_profile == ProcessingProfile.LOCAL_ONLY
            or self.payload_profile == PayloadProfile.LOCAL_ONLY_NO_EGRESS
        ) and self.decision == PrivacyDecision.ALLOW:
            raise ValueError(
                "LOCAL_ONLY / local_only_no_egress validation evidence cannot emit ALLOW"
            )
        if self.processing_profile is not None and self.payload_profile is not None:
            expected_non_offline = derive_payload_profile(
                PrivacyMode.STRICT, self.processing_profile
            )
            if self.payload_profile not in {
                expected_non_offline,
                PayloadProfile.LOCAL_ONLY_NO_EGRESS,
            }:
                raise ValueError(
                    "ValidationEvidence payload_profile conflicts with processing_profile (FR-06)"
                )
        return self


class DetectionEvidence(BaseModel):
    """Unified, provenance-bound detector observation record (H-ADR-04 / H-ADR-09 / H-ADR-12)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence_id: str = Field(min_length=1)
    source_ref: SourceRef
    artifact_sha256: str = Field(pattern=_HEX64_PATTERN)
    detector_id: str = Field(min_length=1)
    detector_version: str = Field(min_length=1)
    model_digest: str | None = Field(default=None, pattern=_HEX64_PATTERN)
    policy_fingerprint: str = Field(min_length=1)
    mark_category: MarkCategory | None = None
    implicit_category: ImplicitSignalCategory | None = None
    support_status: SupportStatus
    observation: ObservationStatus
    c2pa_status: C2paVerificationStatus | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    coordinate_space: str | None = None
    bbox: NormBBox | None = None
    evidence_ref: str | None = None
    reason_codes: tuple[ReasonCode, ...] = ()

    @field_validator("evidence_id", "evidence_ref")
    @classmethod
    def _check_opaque_ids(cls, value: str | None, info: object) -> str | None:
        if value is None:
            return None
        field_name = str(getattr(info, "field_name", "id"))
        return _validate_opaque_id(value, field_name)

    @field_validator("detector_id", "detector_version", "policy_fingerprint")
    @classmethod
    def _check_non_blank_metadata(cls, value: str, info: object) -> str:
        field_name = str(getattr(info, "field_name", "field"))
        return _validate_non_whitespace(value, field_name)

    @model_validator(mode="after")
    def _validate_evidence_invariants(self) -> DetectionEvidence:
        if self.mark_category is None and self.implicit_category is None:
            raise ValueError("DetectionEvidence requires mark_category or implicit_category")
        if (
            self.support_status
            in {SupportStatus.UNSUPPORTED, SupportStatus.UNAVAILABLE, SupportStatus.ERROR}
            and self.observation == ObservationStatus.NOT_DETECTED
        ):
            raise ValueError(
                "UNSUPPORTED, UNAVAILABLE, or ERROR support_status must not emit NOT_DETECTED"
            )
        if (
            self.support_status
            in {SupportStatus.UNSUPPORTED, SupportStatus.UNAVAILABLE, SupportStatus.ERROR}
            and self.observation == ObservationStatus.DETECTED
        ):
            raise ValueError(
                "UNSUPPORTED, UNAVAILABLE, or ERROR support_status must not emit DETECTED"
            )
        if (
            self.support_status == SupportStatus.UNAVAILABLE
            and ReasonCode.DETECTOR_UNAVAILABLE not in self.reason_codes
        ):
            raise ValueError("UNAVAILABLE support_status requires ReasonCode.DETECTOR_UNAVAILABLE")
        if (
            self.support_status == SupportStatus.UNSUPPORTED
            and ReasonCode.UNSUPPORTED_FORMAT not in self.reason_codes
        ):
            raise ValueError("UNSUPPORTED support_status requires ReasonCode.UNSUPPORTED_FORMAT")
        if (
            self.implicit_category == ImplicitSignalCategory.C2PA_CREDENTIAL
            and self.c2pa_status is None
        ):
            raise ValueError("C2PA_CREDENTIAL evidence requires c2pa_status")
        if (
            self.c2pa_status is not None
            and self.implicit_category != ImplicitSignalCategory.C2PA_CREDENTIAL
        ):
            raise ValueError("c2pa_status is only valid for C2PA_CREDENTIAL evidence")
        return self


class IssuerMarkChangeAuthorization(BaseModel):
    """Explicit issuer authorization for non-protective own-mark handling (H-ADR-10 / FR-02)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    auth_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    issuer_id: str = Field(min_length=1)
    issuer_authority_ref: str = Field(min_length=1)  # Org-locked / trusted issuer binding (FR-02)
    authority_source: Literal["org_policy", "issuer_signed", "local_admin"] = "org_policy"
    authority_proof_ref: str | None = None
    mark_family_id: str = Field(min_length=1)
    mark_purpose: Literal["decorative", "experimental_non_protective"]
    approved_method: Literal[
        "clean_source_substitution",
        "issuer_formal_revert",
        "authorized_lab_attenuation",
    ]
    grantor_role: Literal["owner", "org_admin"]
    clean_source_sha256: str | None = Field(default=None, pattern=_HEX64_PATTERN)
    clean_source_ref: str | None = None
    issued_at_utc: str = Field(min_length=1)
    expires_at_utc: str = Field(min_length=1)
    revoked_at_utc: str | None = None

    @field_validator(
        "auth_id",
        "job_id",
        "issuer_id",
        "issuer_authority_ref",
        "authority_proof_ref",
        "mark_family_id",
        "clean_source_ref",
    )
    @classmethod
    def _check_opaque_refs(cls, value: str | None, info: object) -> str | None:
        if value is None:
            return None
        field_name = str(getattr(info, "field_name", "ref"))
        return _validate_opaque_id(value, field_name)

    @model_validator(mode="after")
    def _validate_clean_source_binding(self) -> IssuerMarkChangeAuthorization:
        issued = _parse_iso_utc_timestamp(self.issued_at_utc, "issued_at_utc")
        expires = _parse_iso_utc_timestamp(self.expires_at_utc, "expires_at_utc")
        if expires <= issued:
            raise ValueError("expires_at_utc must be strictly after issued_at_utc")
        if self.revoked_at_utc is not None:
            revoked = _parse_iso_utc_timestamp(self.revoked_at_utc, "revoked_at_utc")
            if revoked < issued:
                raise ValueError("revoked_at_utc must not precede issued_at_utc")
        if self.authority_source == "issuer_signed" and not self.authority_proof_ref:
            raise ValueError("issuer_signed authorization requires authority_proof_ref (FR-02)")
        if self.approved_method == "clean_source_substitution" and (
            not self.clean_source_sha256 or not self.clean_source_ref
        ):
            raise ValueError(
                "clean_source_substitution requires clean_source_sha256 and clean_source_ref"
            )
        return self


class ProjectedTaskBlock(BaseModel):
    """Narrow, strictly bounded H7 task block; forbids media, paths, and raw provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    block_id: str = Field(min_length=1, max_length=128)
    block_type: BlockType
    text: str = Field(default="", max_length=16_000)
    heading_level: int | None = Field(default=None, ge=1, le=6)
    heading_numbering: str | None = Field(default=None, max_length=64)
    code_language: str | None = Field(default=None, max_length=64)
    table_headers: tuple[str, ...] = Field(default=(), max_length=64)
    table_rows: tuple[tuple[str, ...], ...] = Field(default=(), max_length=256)
    equation_display: bool | None = None
    symbol_definitions: dict[str, str] = Field(default_factory=dict)
    chart_nodes: tuple[str, ...] = Field(default=(), max_length=256)
    chart_edges: tuple[tuple[str, str, str], ...] = Field(default=(), max_length=512)
    chart_series_labels: tuple[str, ...] = Field(default=(), max_length=64)
    ocr_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    is_context_neighbor: bool = False
    redaction_uncertain: bool = False

    @field_validator("block_id")
    @classmethod
    def _check_block_id(cls, value: str) -> str:
        return _validate_opaque_id(value, "block_id")

    @field_validator("table_headers")
    @classmethod
    def _check_table_headers_bounds(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for cell in values:
            if len(cell) > _MAX_HEADER_LEN:
                raise ValueError(f"table_headers entry exceeds {_MAX_HEADER_LEN} chars")
        return values

    @field_validator("table_rows")
    @classmethod
    def _check_table_rows_bounds(
        cls, rows: tuple[tuple[str, ...], ...]
    ) -> tuple[tuple[str, ...], ...]:
        for row in rows:
            if len(row) > 64:
                raise ValueError("table_rows row exceeds 64 columns")
            for cell in row:
                if len(cell) > _MAX_CELL_LEN:
                    raise ValueError(f"table_rows cell exceeds {_MAX_CELL_LEN} chars")
        return rows

    @field_validator("symbol_definitions")
    @classmethod
    def _check_symbol_definitions_bounds(cls, mapping: dict[str, str]) -> dict[str, str]:
        if len(mapping) > _MAX_SYMBOL_COUNT:
            raise ValueError(f"symbol_definitions exceeds {_MAX_SYMBOL_COUNT} entries")
        for key, val in mapping.items():
            if not key.strip() or len(key) > _MAX_SYMBOL_KEY_LEN:
                raise ValueError(f"symbol_definitions key must be 1..{_MAX_SYMBOL_KEY_LEN} chars")
            if len(val) > _MAX_SYMBOL_VAL_LEN:
                raise ValueError(f"symbol_definitions value exceeds {_MAX_SYMBOL_VAL_LEN} chars")
        return mapping

    @field_validator("chart_nodes")
    @classmethod
    def _check_chart_nodes_bounds(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for item in values:
            if len(item) > _MAX_CHART_NODE_LEN:
                raise ValueError(f"chart_nodes entry exceeds {_MAX_CHART_NODE_LEN} chars")
        return values

    @field_validator("chart_edges")
    @classmethod
    def _check_chart_edges_bounds(
        cls, values: tuple[tuple[str, str, str], ...]
    ) -> tuple[tuple[str, str, str], ...]:
        for edge in values:
            for item in edge:
                if len(item) > _MAX_CHART_NODE_LEN:
                    raise ValueError(f"chart_edges element exceeds {_MAX_CHART_NODE_LEN} chars")
        return values

    @field_validator("chart_series_labels")
    @classmethod
    def _check_chart_series_labels_bounds(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for item in values:
            if len(item) > _MAX_CHART_LABEL_LEN:
                raise ValueError(f"chart_series_labels entry exceeds {_MAX_CHART_LABEL_LEN} chars")
        return values


class StructuredTaskContent(BaseModel):
    """Versioned, zero-media structured DTO permitted inside B/C vendor envelopes (H-ADR-14)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["h7.task.v1"] = "h7.task.v1"
    task_id: str = Field(min_length=1, max_length=128)
    task_kind: TaskKind
    target_language: str | None = Field(default=None, max_length=32)
    blocks: tuple[ProjectedTaskBlock, ...] = Field(min_length=1, max_length=64)

    @field_validator("task_id")
    @classmethod
    def _check_task_id(cls, value: str) -> str:
        return _validate_opaque_id(value, "task_id")

    @model_validator(mode="after")
    def _enforce_task_field_allowlist(self) -> StructuredTaskContent:
        neighbor_allowed_types = {
            BlockType.HEADING,
            BlockType.PARAGRAPH,
            BlockType.LIST,
            BlockType.CODE,
        }
        primary_count = 0
        for blk in self.blocks:
            if blk.is_context_neighbor:
                if self.task_kind == TaskKind.SUMMARIZE_TRANSLATE:
                    raise ValueError(
                        "SUMMARIZE_TRANSLATE only receives approved primary text/table blocks"
                    )
                if blk.block_type not in neighbor_allowed_types:
                    raise ValueError(
                        "context neighbor blocks may only use HEADING/PARAGRAPH/LIST/CODE"
                    )
                if (
                    blk.table_headers
                    or blk.table_rows
                    or blk.symbol_definitions
                    or blk.chart_nodes
                    or blk.chart_edges
                    or blk.chart_series_labels
                ):
                    raise ValueError(
                        "context neighbor blocks must not carry table, equation, or chart payloads"
                    )
                continue

            primary_count += 1
            if self.task_kind == TaskKind.LAYOUT_POLISH:
                if blk.block_type == BlockType.FIGURE:
                    raise ValueError(
                        "LAYOUT_POLISH primary blocks must not include FIGURE blocks"
                    )
            elif self.task_kind == TaskKind.OCR_REPAIR:
                if blk.block_type not in (neighbor_allowed_types | {BlockType.EQUATION}):
                    raise ValueError(
                        "OCR_REPAIR primary blocks must be text, code, or equation blocks"
                    )
                if blk.table_headers or blk.table_rows:
                    raise ValueError("OCR_REPAIR blocks must not carry table payloads")
            elif self.task_kind == TaskKind.TABLE_REBUILD:
                if blk.block_type != BlockType.TABLE:
                    raise ValueError("TABLE_REBUILD primary blocks must have block_type=TABLE")
            elif self.task_kind == TaskKind.EQUATION_EXPLAIN:
                if blk.block_type != BlockType.EQUATION:
                    raise ValueError(
                        "EQUATION_EXPLAIN primary blocks must have block_type=EQUATION"
                    )
                if blk.table_headers or blk.table_rows:
                    raise ValueError("EQUATION_EXPLAIN must not carry table payloads")
            elif self.task_kind == TaskKind.CHART_REBUILD:
                if blk.block_type != BlockType.FIGURE:
                    raise ValueError("CHART_REBUILD primary blocks must have block_type=FIGURE")
                if blk.table_headers or blk.table_rows:
                    raise ValueError("CHART_REBUILD must not carry raw table payloads")
            elif self.task_kind == TaskKind.SUMMARIZE_TRANSLATE:
                if blk.block_type == BlockType.FIGURE:
                    raise ValueError("SUMMARIZE_TRANSLATE must not carry FIGURE blocks")

            if self.task_kind != TaskKind.EQUATION_EXPLAIN and blk.symbol_definitions:
                raise ValueError("symbol_definitions only allowed for EQUATION_EXPLAIN")
            if self.task_kind != TaskKind.CHART_REBUILD and (
                blk.chart_nodes or blk.chart_edges or blk.chart_series_labels
            ):
                raise ValueError("chart_* fields only allowed for CHART_REBUILD")

        if primary_count < 1:
            raise ValueError("StructuredTaskContent requires at least one non-neighbor block")
        return self


_SYSTEM_FORBIDDEN_MARKERS: tuple[str, ...] = (
    "data:image/",
    "image_url",
    "file://",
    "permitted_field_refs",
    "baseline_block_digests",
    "cumulative_disclosure_ref",
    "source_authorization_ref",
    "excluded_refs_and_reasons",
)
_BASE64_IMAGE_MAGIC_RE = re.compile(
    r"(?:iVBORw0KGgo|/9j/4AAQ|R0lGOD(?:lh|dh)|UklGR[A-Za-z0-9+/]{4,})"
)
_LOCAL_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\[A-Za-z0-9._-]+\\|/(?:Users|home|var|tmp|etc|mnt|proc)/)"
)


class OpenAIStructuredMessageAllowlist(BaseModel):
    """Strict positive allowlist for one message in a B/C OpenAI wire envelope (FR-04)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "user"]
    content: str = Field(min_length=1, max_length=256_000)

    @field_validator("content")
    @classmethod
    def _reject_data_uri_or_blank(cls, value: str) -> str:
        _validate_non_whitespace(value, "content")
        lowered = value.lower()
        if "data:image/" in lowered:
            raise ValueError("B/C structured wire message must not contain data:image/ URIs")
        if _BASE64_IMAGE_MAGIC_RE.search(value):
            raise ValueError("B/C structured wire message must not contain raw base64 image data")
        return value

    @model_validator(mode="after")
    def _enforce_system_message_hygiene(self) -> OpenAIStructuredMessageAllowlist:
        if self.role == "system":
            if len(self.content) > 8_192:
                raise ValueError("B/C structured system message exceeds 8192 char limit")
            lowered = self.content.lower()
            for marker in _SYSTEM_FORBIDDEN_MARKERS:
                if marker in lowered:
                    raise ValueError(
                        "B/C structured system message contains forbidden marker "
                        f"{marker!r} (FR-04)"
                    )
            if _LOCAL_PATH_RE.search(self.content):
                raise ValueError(
                    "B/C structured system message must not contain local filesystem paths (FR-04)"
                )
        return self


class OpenAIStructuredResponseFormatAllowlist(BaseModel):
    """Strict positive allowlist for ``response_format`` in a B/C wire envelope (FR-04)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["json_object", "text"]


class OpenAIStructuredWireEnvelopeAllowlist(BaseModel):
    """Positive wire envelope schema for B/C OpenAI-compatible requests (H-ADR-14 / FR-04)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str = Field(min_length=1, max_length=256)
    messages: tuple[OpenAIStructuredMessageAllowlist, ...] = Field(min_length=1, max_length=4)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=32_768)
    response_format: OpenAIStructuredResponseFormatAllowlist | None = None

    @model_validator(mode="after")
    def _require_valid_user_structured_task_content(
        self,
    ) -> OpenAIStructuredWireEnvelopeAllowlist:
        user_messages = [msg for msg in self.messages if msg.role == "user"]
        if len(user_messages) != 1:
            raise ValueError(
                "B/C OpenAIStructuredWireEnvelopeAllowlist requires exactly one user message"
            )
        StructuredTaskContent.model_validate_json(user_messages[0].content)
        return self


class ProposedBlockChange(BaseModel):
    """Untrusted cloud proposal scoped to one baseline-bound block (H-ADR-15)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target_block_id: str = Field(min_length=1, max_length=128)
    expected_baseline_sha256: str = Field(pattern=_HEX64_PATTERN)
    change_kind: Literal[
        "layout_normalize",
        "ocr_text_suggestion",
        "table_structure_fix",
        "equation_explanation",
        "summary_or_translation",
        "chart_description",
    ]
    proposed_text: str | None = Field(default=None, max_length=16_000)
    proposed_heading_level: int | None = Field(default=None, ge=1, le=6)
    proposed_table_headers: tuple[str, ...] | None = Field(default=None, max_length=64)
    proposed_table_rows: tuple[tuple[str, ...], ...] | None = Field(default=None, max_length=256)
    is_model_derived: bool = False
    rationale: str = Field(default="", max_length=512)

    @field_validator("target_block_id")
    @classmethod
    def _check_target_block_id(cls, value: str) -> str:
        return _validate_opaque_id(value, "target_block_id")

    @field_validator("proposed_table_headers")
    @classmethod
    def _check_proposed_table_headers(
        cls, values: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        if values is None:
            return None
        for cell in values:
            if len(cell) > _MAX_HEADER_LEN:
                raise ValueError(f"proposed_table_headers entry exceeds {_MAX_HEADER_LEN} chars")
        return values

    @field_validator("proposed_table_rows")
    @classmethod
    def _check_proposed_table_rows(
        cls, rows: tuple[tuple[str, ...], ...] | None
    ) -> tuple[tuple[str, ...], ...] | None:
        if rows is None:
            return None
        for row in rows:
            if len(row) > 64:
                raise ValueError("proposed_table_rows row exceeds 64 columns")
            for cell in row:
                if len(cell) > _MAX_CELL_LEN:
                    raise ValueError(f"proposed_table_rows cell exceeds {_MAX_CELL_LEN} chars")
        return rows

    @model_validator(mode="after")
    def _enforce_model_derived_flag(self) -> ProposedBlockChange:
        if self.change_kind in _MODEL_DERIVED_CHANGE_KINDS and not self.is_model_derived:
            raise ValueError(
                f"change_kind={self.change_kind!r} must set is_model_derived=True (H-ADR-15)"
            )
        return self


class TaskUncertaintyItem(BaseModel):
    """Explicit uncertainty marker emitted instead of fabricating content (PR-009 / H-ADR-15)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    block_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=512)
    unreadable_or_ambiguous: bool = True

    @field_validator("block_id")
    @classmethod
    def _check_uncertainty_block_id(cls, value: str) -> str:
        return _validate_opaque_id(value, "block_id")


class StructuredTaskResult(BaseModel):
    """Untrusted cloud proposals; cannot alter authorization or execute actions (H-ADR-15)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["h7.result.v1"] = "h7.result.v1"
    task_id: str = Field(min_length=1, max_length=128)
    task_kind: TaskKind
    proposed_changes: tuple[ProposedBlockChange, ...] = Field(default=(), max_length=128)
    uncertainties: tuple[TaskUncertaintyItem, ...] = Field(default=(), max_length=128)

    @field_validator("task_id")
    @classmethod
    def _check_result_task_id(cls, value: str) -> str:
        return _validate_opaque_id(value, "task_id")

    @model_validator(mode="after")
    def _enforce_task_kind_change_binding(self) -> StructuredTaskResult:
        allowed_kinds = _TASK_KIND_ALLOWED_CHANGE_KINDS[self.task_kind.value]
        for change in self.proposed_changes:
            if change.change_kind not in allowed_kinds:
                raise ValueError(
                    f"change_kind={change.change_kind!r} is not allowed for "
                    f"task_kind={self.task_kind.value!r}"
                )
        return self


class ValidationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    validation_id: str = Field(min_length=1)
    decision: PrivacyDecision
    policy_fingerprint: str = Field(min_length=1)
    request_sha256: str = Field(pattern=_HEX64_PATTERN)
    reason_codes: tuple[ReasonCode, ...]
    validator_version: str = Field(min_length=1)
    checked_at_utc: str = Field(min_length=1)
    evidence: ValidationEvidence | None = None

    @model_validator(mode="after")
    def _validate_attached_evidence(self) -> ValidationResult:
        if self.evidence is not None:
            if self.evidence.request_sha256 != self.request_sha256:
                raise ValueError("ValidationResult.evidence.request_sha256 mismatch")
            if self.evidence.decision != self.decision:
                raise ValueError("ValidationResult.evidence.decision mismatch")
        return self


class ApprovedRequest(BaseModel):
    """Issued by trusted gateway, persisted in SQLite, and protected by LocalKeyProvider HMAC."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    approval_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    purpose: RequestPurpose
    destination_id: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    request_sha256: str = Field(pattern=_HEX64_PATTERN)
    policy_fingerprint: str = Field(min_length=1)
    authorization_id: str = Field(min_length=1)
    validation_id: str = Field(min_length=1)
    dispatch_state: ApprovalDispatchState = ApprovalDispatchState.ISSUED
    issued_at_utc: str = Field(min_length=1)
    expires_at_utc: str = Field(min_length=1)
    consumed_at_utc: str | None = None
    mac_hex: str = Field(pattern=_HEX64_PATTERN)


__all__ = [
    "ApprovalDispatchState",
    "ApprovedDestination",
    "ApprovedRequest",
    "AuthorizationRecord",
    "C2paVerificationStatus",
    "CoordinateTransformStep",
    "DestinationTrustClass",
    "DetectionEvidence",
    "EvidenceCoverageStatus",
    "IdentityTrustTier",
    "ImplicitSignalCategory",
    "IssuerMarkChangeAuthorization",
    "MarkCategory",
    "ObservationStatus",
    "OpenAIStructuredMessageAllowlist",
    "OpenAIStructuredResponseFormatAllowlist",
    "OpenAIStructuredWireEnvelopeAllowlist",
    "PayloadProfile",
    "PrivacyDecision",
    "PrivacyFinding",
    "PrivacyJobState",
    "PrivacyMode",
    "PrivacyViewMetadata",
    "ProcessingProfile",
    "ProjectedTaskBlock",
    "ProposedBlockChange",
    "ReasonCode",
    "RequestPurpose",
    "SanitizedArtifactRef",
    "SourceClassification",
    "SourceRef",
    "StructuredTaskContent",
    "StructuredTaskResult",
    "SupportStatus",
    "TaskKind",
    "TaskUncertaintyItem",
    "ValidationEvidence",
    "ValidationResult",
    "VendorGovernanceMetadata",
    "derive_payload_profile",
]
