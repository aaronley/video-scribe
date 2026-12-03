"""Video-Scribe Privacy Shield — local-first privacy preprocessing and egress control."""

from __future__ import annotations

from video_scribe.privacy.audit import (
    AUDIT_EVENT_TYPES,
    PrivacyAuditLogger,
    build_job_audit_summary,
    redact_secrets_from_mapping,
    redact_secrets_from_text,
)
from video_scribe.privacy.gateway import (
    DNSResolver,
    PrivacyGateway,
    PrivacyGuardedAsyncTransport,
    PrivacyGuardedTransport,
    create_passthrough_async_client,
    create_passthrough_sync_client,
    default_dns_resolver,
)
from video_scribe.privacy.keystore import (
    APPROVAL_MAC_FIELDS,
    KEY_FILE_ENV_VAR,
    LocalKeyProvider,
    canonical_approval_mac_message,
)
from video_scribe.privacy.models import (
    AuditSinkProtocol,
    CandidateValidatorProtocol,
    EnginePrepareOutcome,
    ImmutableOutboundPayload,
    ManualRedactionBox,
    PolicyEvaluation,
    PolicyEvaluatorProtocol,
    PreparedFrameArtifact,
    PrivacyContext,
    PrivacyError,
    PrivacyGatewayError,
    PrivacyKeystoreError,
    PrivacyPolicyError,
    PrivacyValidationError,
    SanitizationPlan,
    TextRedactionOp,
    compute_outbound_request_sha256,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.validator import (
    VALIDATOR_VERSION,
    PrivacyValidator,
    require_allow,
)

__all__ = [
    "APPROVAL_MAC_FIELDS",
    "AUDIT_EVENT_TYPES",
    "AuditSinkProtocol",
    "CandidateValidatorProtocol",
    "DNSResolver",
    "EnginePrepareOutcome",
    "ImmutableOutboundPayload",
    "KEY_FILE_ENV_VAR",
    "LocalKeyProvider",
    "ManualRedactionBox",
    "PolicyEvaluation",
    "PolicyEvaluatorProtocol",
    "PreparedFrameArtifact",
    "PrivacyAuditLogger",
    "PrivacyContext",
    "PrivacyError",
    "PrivacyGateway",
    "PrivacyGatewayError",
    "PrivacyGuardedAsyncTransport",
    "PrivacyGuardedTransport",
    "PrivacyKeystoreError",
    "PrivacyPolicyEngine",
    "PrivacyPolicyError",
    "PrivacyValidationError",
    "PrivacyValidator",
    "SanitizationPlan",
    "TextRedactionOp",
    "VALIDATOR_VERSION",
    "build_job_audit_summary",
    "canonical_approval_mac_message",
    "compute_outbound_request_sha256",
    "create_passthrough_async_client",
    "create_passthrough_sync_client",
    "default_dns_resolver",
    "redact_secrets_from_mapping",
    "redact_secrets_from_text",
    "require_allow",
]
