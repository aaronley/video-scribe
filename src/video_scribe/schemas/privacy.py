"""Cross-module Pydantic v2 Privacy Shield contracts (Phase 15 frozen SSOT)."""

from __future__ import annotations

import ipaddress
import math
import re
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_scribe.schemas.document_ir import NormBBox, PrivacyViewMetadata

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


class ValidationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    validation_id: str = Field(min_length=1)
    decision: PrivacyDecision
    policy_fingerprint: str = Field(min_length=1)
    request_sha256: str = Field(pattern=_HEX64_PATTERN)
    reason_codes: tuple[ReasonCode, ...]
    validator_version: str = Field(min_length=1)
    checked_at_utc: str = Field(min_length=1)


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
    "CoordinateTransformStep",
    "DestinationTrustClass",
    "MarkCategory",
    "PrivacyDecision",
    "PrivacyFinding",
    "PrivacyJobState",
    "PrivacyMode",
    "PrivacyViewMetadata",
    "ReasonCode",
    "RequestPurpose",
    "SanitizedArtifactRef",
    "SourceClassification",
    "SourceRef",
    "ValidationResult",
]
