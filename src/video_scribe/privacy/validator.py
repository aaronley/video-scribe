"""Independent candidate-byte validator (PR-007 / ADR-04).

The validator deliberately ignores sanitizer completion flags and never reads
the local disk. It re-parses the frozen ``ImmutableOutboundPayload.body_bytes``
and re-derives every decision from those bytes.
"""

from __future__ import annotations

import base64
import io
import json
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from email.policy import default as email_policy
from typing import Any

from PIL import Image
from pydantic import ValidationError

from video_scribe.config import PrivacyConfig
from video_scribe.privacy._shared import parse_utc_timestamp as _parse_utc
from video_scribe.privacy._shared import tighten_decision as _tighten
from video_scribe.privacy.metadata import verify_image_metadata_clean
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PrivacyPolicyError,
    PrivacyValidationError,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.semantic_engines import (
    EXTRA_CREDENTIAL_SPECS,
    iter_custom_rule_matches,
    iter_multilingual_mark_matches,
    normalize_text_for_detection,
)
from video_scribe.schemas.document_ir import BlockType, NormBBox
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    EvidenceCoverageStatus,
    OpenAIStructuredWireEnvelopeAllowlist,
    PayloadProfile,
    PrivacyDecision,
    PrivacyMode,
    ProcessingProfile,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    StructuredTaskContent,
    ValidationEvidence,
    ValidationResult,
)

VALIDATOR_VERSION = "privacy-validator/1"

_PROCESSING_RANK: dict[ProcessingProfile, int] = {
    ProcessingProfile.SANITIZED_MEDIA: 1,
    ProcessingProfile.STRUCTURED_ONLY: 2,
    ProcessingProfile.TASK_MINIMAL: 3,
    ProcessingProfile.LOCAL_ONLY: 4,
}
_PAYLOAD_RANK: dict[PayloadProfile, int] = {
    PayloadProfile.SANITIZED_MEDIA: 1,
    PayloadProfile.STRUCTURED_ONLY: 2,
    PayloadProfile.TASK_MINIMAL: 3,
    PayloadProfile.LOCAL_ONLY_NO_EGRESS: 4,
}
_PAYLOAD_FOR_PROCESSING: dict[ProcessingProfile, PayloadProfile] = {
    ProcessingProfile.SANITIZED_MEDIA: PayloadProfile.SANITIZED_MEDIA,
    ProcessingProfile.STRUCTURED_ONLY: PayloadProfile.STRUCTURED_ONLY,
    ProcessingProfile.TASK_MINIMAL: PayloadProfile.TASK_MINIMAL,
    ProcessingProfile.LOCAL_ONLY: PayloadProfile.LOCAL_ONLY_NO_EGRESS,
}

_DEFAULT_CANARIES = (
    "CANARY_EMAIL_9941@corp.invalid",
    "CANARY_EMP_88120",
    "sk-fake-canary-00000000000000000000",
)
_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
)
_PROTECTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bTOP\s*SECRET\b"),
    re.compile(r"(?i)\bSECRET\b"),
    re.compile(r"(?i)\bPROTECTED\b"),
    re.compile(r"(?i)\bCONFIDENTIAL\b"),
    re.compile(r"绝密"),
    re.compile(r"机密"),
    re.compile(r"受保护"),
)
_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9:/])[A-Za-z]:[\\/][^\s\"'<>|]+"),
    re.compile(r"(?<![A-Za-z0-9:/])(?:\\\\|//)[A-Za-z0-9._-]+(?:[\\/][^\s\"'<>|]+)+"),
    re.compile(
        r"(?<![A-Za-z0-9_.:/-])/(?:Users|home|tmp|var|etc|root|opt|private|mnt)/"
        r"[^\s\"'<>|]*"
    ),
    re.compile(r"(?i)\bfile://[^\s\"'<>|]*"),
)
_DATA_IMAGE_RE = re.compile(
    r"data:image/[A-Za-z0-9.+-]+;base64,([A-Za-z0-9+/=\s]+)", re.IGNORECASE
)
_IMAGE_BASE64_KEYS = frozenset(
    {
        "image_base64",
        "image_b64",
        "frame_base64",
        "image_data",
        "png_base64",
        "jpeg_base64",
    }
)
_IMAGE_BASE64_MAGIC = ("iVBORw0KGgo", "/9j/", "UklGR", "R0lGOD")
_MULTIPART_FILENAME_RE = re.compile(r"audio\.[A-Za-z0-9]{1,8}")


def _iter_keyed_strings(value: Any, parent: str | None = None) -> Iterable[tuple[str | None, str]]:
    """Yield ``(nearest_key, string)`` so bare Base64 image fields keep their key."""
    if isinstance(value, str):
        yield parent, value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            yield parent, key_text
            yield from _iter_keyed_strings(item, key_text)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_keyed_strings(item, parent)


class PrivacyValidator:
    """Re-check the exact bytes that will leave the machine before any dispatch."""

    def __init__(
        self,
        policy_engine: PrivacyPolicyEngine,
        *,
        config: PrivacyConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        validator_version: str = VALIDATOR_VERSION,
    ) -> None:
        self.policy_engine = policy_engine
        self.config = config or policy_engine.config
        self._clock = clock or (lambda: datetime.now(UTC))
        self.validator_version = validator_version

    def validate_candidate_request(
        self,
        payload: ImmutableOutboundPayload,
        *,
        authorization: AuthorizationRecord | None = None,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        known_canaries: Sequence[str] = (),
        unreadable_regions: Sequence[NormBBox] = (),
        detector_unavailable: bool = False,
        processing_profile: ProcessingProfile | None = None,
        payload_profile: PayloadProfile | None = None,
        validator_profile: str = VALIDATOR_VERSION,
        model_digests: tuple[str, ...] = (),
        coverage_status: EvidenceCoverageStatus = EvidenceCoverageStatus.COMPLETE,
        expires_at_utc: str | None = None,
        permitted_field_refs: Sequence[str] | None = None,
    ) -> ValidationResult:
        reasons: list[ReasonCode] = []
        decision = PrivacyDecision.ALLOW

        def require(candidate: PrivacyDecision, *codes: ReasonCode) -> None:
            nonlocal decision
            decision = _tighten(decision, candidate)
            for code in codes:
                if code not in reasons:
                    reasons.append(code)

        effective_processing = self._tightened_processing(processing_profile, require)
        effective_payload = self._tightened_payload(
            payload_profile, require, processing=effective_processing
        )

        if self.policy_engine.is_offline:
            require(PrivacyDecision.BLOCK, ReasonCode.OFFLINE_MODE)

        self._check_artifact_refs(payload, require)
        content_type = payload.content_type.split(";", 1)[0].strip().lower()
        if content_type in {"application/json", "text/json"} or content_type.endswith("+json"):
            self._check_json_body(payload, known_canaries, require)
        elif content_type.startswith("multipart/") or payload.purpose == (
            RequestPurpose.AUDIO_ASR
        ):
            # Keep the boundary (full header value) for the real MIME parser.
            self._check_audio_body(payload, payload.content_type, known_canaries, require)
        else:
            # Unknown/non-JSON/non-multipart bodies must fail closed (even when
            # empty), but we still decode and scan the raw bytes instead of
            # skipping content checks.
            require(PrivacyDecision.BLOCK, ReasonCode.UNSUPPORTED_FORMAT)
            if not payload.body_bytes:
                require(PrivacyDecision.REVIEW, ReasonCode.PAYLOAD_MISMATCH)
            self._scan_raw_body(payload, known_canaries, require)

        if effective_payload in {PayloadProfile.STRUCTURED_ONLY, PayloadProfile.TASK_MINIMAL}:
            self._check_structured_wire(payload, known_canaries, require)
            if permitted_field_refs is not None:
                self._check_permitted_fields(payload, permitted_field_refs, require)

        self._check_destination(payload, require)
        self._check_authorization(
            payload,
            authorization,
            source_classification,
            require,
        )

        if detector_unavailable:
            fallback = (
                PrivacyDecision.LOCAL_ONLY
                if self.config.mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
                else PrivacyDecision.REVIEW
            )
            require(fallback, ReasonCode.DETECTOR_UNAVAILABLE)
        if unreadable_regions:
            require(PrivacyDecision.REVIEW, ReasonCode.CONTENT_LOSS)
        if coverage_status != EvidenceCoverageStatus.COMPLETE:
            require(PrivacyDecision.LOCAL_ONLY, ReasonCode.UNVALIDATED_CONTEXT)

        checked_at = self._clock()
        expiry = expires_at_utc or (checked_at + timedelta(hours=24)).isoformat(
            timespec="seconds"
        )
        evidence: ValidationEvidence | None
        try:
            evidence = ValidationEvidence(
                request_sha256=payload.request_sha256,
                artifact_digests=tuple(ref.sha256 for ref in payload.artifact_refs),
                validation_profile=validator_profile,
                validator_versions=(self.validator_version,),
                model_digests=model_digests,
                decision=decision,
                coverage_status=coverage_status,
                expires_at_utc=expiry,
                processing_profile=effective_processing,
                payload_profile=effective_payload,
            )
        except ValueError:
            require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)
            evidence = None

        return ValidationResult(
            validation_id=uuid.uuid4().hex,
            decision=decision,
            policy_fingerprint=self.policy_engine.policy_fingerprint,
            request_sha256=payload.request_sha256,
            reason_codes=tuple(reasons),
            validator_version=self.validator_version,
            checked_at_utc=checked_at.isoformat(timespec="seconds"),
            evidence=evidence,
        )

    def _tightened_processing(
        self,
        requested: ProcessingProfile | None,
        require: Callable[..., None],
    ) -> ProcessingProfile:
        base = self.config.effective_processing_profile
        if requested is None:
            return base
        if _PROCESSING_RANK[requested] < _PROCESSING_RANK[base]:
            require(PrivacyDecision.BLOCK, ReasonCode.PROFILE_DOWNGRADE_FORBIDDEN)
            return base
        return requested

    def _tightened_payload(
        self,
        requested: PayloadProfile | None,
        require: Callable[..., None],
        *,
        processing: ProcessingProfile,
    ) -> PayloadProfile:
        base = self.config.effective_payload_profile
        derived = _PAYLOAD_FOR_PROCESSING[processing]
        minimum = (
            derived
            if _PAYLOAD_RANK[derived] >= _PAYLOAD_RANK[base]
            else base
        )
        if requested is None:
            return minimum
        if _PAYLOAD_RANK[requested] < _PAYLOAD_RANK[minimum]:
            require(PrivacyDecision.BLOCK, ReasonCode.PROFILE_DOWNGRADE_FORBIDDEN)
            return minimum
        return requested

    def _check_permitted_fields(
        self,
        payload: ImmutableOutboundPayload,
        permitted_field_refs: Sequence[str],
        require: Callable[..., None],
    ) -> None:
        try:
            envelope = OpenAIStructuredWireEnvelopeAllowlist.model_validate_json(
                payload.body_bytes
            )
            user_messages = [
                message for message in envelope.messages if message.role == "user"
            ]
            if len(user_messages) != 1:
                raise ValueError("exactly one user message is required")
            contents = tuple(
                StructuredTaskContent.model_validate_json(message.content)
                for message in user_messages
            )
        except (ValidationError, ValueError):
            require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)
            return
        permitted = {str(item) for item in permitted_field_refs}
        permitted_ids = {item.split(":", 1)[0] for item in permitted}
        for content in contents:
            for block in content.blocks:
                if block.block_id not in permitted_ids:
                    require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)
                    continue
                fields: set[str] = set()
                if block.text:
                    fields.add("text")
                if block.heading_level is not None or block.heading_numbering:
                    fields.add("heading")
                if block.code_language:
                    fields.add("code")
                if block.table_headers or block.table_rows:
                    fields.add("table")
                if (
                    block.equation_display
                    or block.block_type == BlockType.EQUATION
                    or block.symbol_definitions
                ):
                    fields.add("equation")
                if (
                    block.block_type == BlockType.FIGURE
                    or block.chart_nodes
                    or block.chart_edges
                    or block.chart_series_labels
                ):
                    fields.add("chart")
                for field in fields:
                    if f"{block.block_id}:{field}" not in permitted:
                        require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)

    def _check_structured_wire(
        self,
        payload: ImmutableOutboundPayload,
        known_canaries: Sequence[str],
        require: Callable[..., None],
    ) -> None:
        """FR-04 positive allowlist: B/C wire bodies are JSON-only, zero media."""
        for ref in payload.artifact_refs:
            media_type = ref.content_type.split(";", 1)[0].strip().lower()
            if media_type.startswith(("image/", "audio/", "video/")):
                require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
        content_type = payload.content_type.split(";", 1)[0].strip().lower()
        if content_type not in {"application/json", "text/json"}:
            require(PrivacyDecision.BLOCK, ReasonCode.UNSUPPORTED_FORMAT)
            return
        try:
            OpenAIStructuredWireEnvelopeAllowlist.model_validate_json(payload.body_bytes)
        except ValidationError:
            require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)
            return
        self._scan_raw_body(payload, known_canaries, require)

    # ------------------------------------------------------------------ body checks
    def _check_json_body(
        self,
        payload: ImmutableOutboundPayload,
        known_canaries: Sequence[str],
        require: Callable[..., None],
    ) -> None:
        try:
            document = json.loads(payload.body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)
            return
        if isinstance(document, Mapping) and document.get("structured_projection") is True:
            self._check_structured_projection(document, require)
        canaries = self._canaries(known_canaries)
        for key, text in _iter_keyed_strings(document):
            lookup = (key or "").strip().lower()
            stripped = text.strip()
            is_data_uri = bool(
                re.match(r"(?i)^data:image/[a-z0-9.+-]+;base64,", stripped)
            )
            looks_like_bare_image = stripped.startswith(_IMAGE_BASE64_MAGIC) and not (
                is_data_uri
            )
            if is_data_uri or lookup in _IMAGE_BASE64_KEYS or looks_like_bare_image:
                # Sidecar-style JSON often carries a naked Base64 frame instead
                # of a data: URI; both must get the same independent EXIF/XMP
                # re-check (P0-3). Verified images are not text-scanned again.
                if self._check_data_image(text, require):
                    continue
            self._scan_text(text, canaries, require)

    def _check_structured_projection(
        self,
        document: Mapping[str, Any],
        require: Callable[..., None],
    ) -> None:
        figures = document.get("figures")
        count = len(figures) if isinstance(figures, list) else 0
        if not self.config.projection.allow_authorized_figure_crops and count:
            require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
        if count > self.config.projection.max_figure_crops_per_batch:
            require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)

    def _scan_raw_body(
        self,
        payload: ImmutableOutboundPayload,
        known_canaries: Sequence[str],
        require: Callable[..., None],
    ) -> None:
        canaries = self._canaries(known_canaries)
        self._scan_text(payload.body_bytes.decode("utf-8", errors="replace"), canaries, require)
        self._scan_text(payload.body_bytes.decode("latin-1", errors="replace"), canaries, require)

    @staticmethod
    def _canaries(known_canaries: Sequence[str]) -> tuple[str, ...]:
        return tuple(_DEFAULT_CANARIES) + tuple(
            canary for canary in known_canaries if canary
        )

    def _scan_text(
        self,
        text: str,
        canaries: Sequence[str],
        require: Callable[..., None],
    ) -> None:
        lowered = text.lower()
        normalized = normalize_text_for_detection(text).normalized
        normalized_lowered = normalized.lower()
        if any(
            canary.lower() in lowered
            or normalize_text_for_detection(canary).normalized.lower() in normalized_lowered
            for canary in canaries
        ):
            require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
        credential_patterns = (*_CREDENTIAL_PATTERNS, *(p for _, p in EXTRA_CREDENTIAL_SPECS))
        if any(pattern.search(normalized) for pattern in credential_patterns):
            require(PrivacyDecision.BLOCK, ReasonCode.CREDENTIAL_DETECTED)
        if any(pattern.search(text) for pattern in _PATH_PATTERNS):
            require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
        protected_hit = any(pattern.search(text) for pattern in _PROTECTED_PATTERNS) or any(
            pattern.search(normalized) for pattern in _PROTECTED_PATTERNS
        )
        if protected_hit or next(iter_multilingual_mark_matches(normalized), None) is not None:
            require(PrivacyDecision.BLOCK, ReasonCode.PROTECTED_MARK)
        for term in self.config.semantic.high_sensitivity_terms:
            if term and term.lower() in normalized.lower():
                require(PrivacyDecision.BLOCK, ReasonCode.SECRET_BODY)
        for rule in self.config.semantic.custom_rules:
            if next(iter_custom_rule_matches(rule, normalized), None) is not None:
                decision = rule.decision_floor or PrivacyDecision.BLOCK
                codes = (rule.policy_reason,) if rule.policy_reason else ()
                require(decision, *codes)
        for match in _DATA_IMAGE_RE.finditer(text):
            self._check_data_image(match.group(1), require)

    def _check_data_image(
        self,
        encoded: str,
        require: Callable[..., None],
    ) -> bool:
        cleaned = encoded.strip()
        if cleaned.lower().startswith("data:image/"):
            comma = cleaned.find(",")
            if comma < 0:
                require(PrivacyDecision.REVIEW, ReasonCode.UNSUPPORTED_FORMAT)
                return False
            cleaned = cleaned[comma + 1 :]
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", cleaned), validate=True)
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
                if image.getexif():
                    require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
                info_keys = {str(key).lower() for key in image.info}
                text_chunks = getattr(image, "text", {}) or {}
                residual = any(
                    key in info_keys
                    for key in (
                        "exif",
                        "xmp",
                        "iptc",
                        "photoshop",
                        "thumbnail",
                        "comment",
                        "parameters",
                        "xml:com.adobe.xmp",
                    )
                ) or bool(text_chunks)
                if residual:
                    require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
            try:
                residual_fields = verify_image_metadata_clean(raw)
            except PrivacyValidationError:
                require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
            else:
                if residual_fields:
                    require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
            return True
        except Exception:
            require(PrivacyDecision.REVIEW, ReasonCode.UNSUPPORTED_FORMAT)
            return False

    def _check_audio_body(
        self,
        payload: ImmutableOutboundPayload,
        content_type: str,
        known_canaries: Sequence[str],
        require: Callable[..., None],
    ) -> None:
        if not self.config.allow_raw_audio_upload:
            require(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
            return
        if not content_type.startswith("multipart/"):
            require(PrivacyDecision.BLOCK, ReasonCode.UNSUPPORTED_FORMAT)
            return
        canaries = self._canaries(known_canaries)
        raw = (
            b"Content-Type: "
            + content_type.encode("latin-1", errors="replace")
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + payload.body_bytes
        )
        try:
            message = BytesParser(policy=email_policy).parsebytes(raw)
        except Exception:
            require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)
            return
        if not message.is_multipart():
            require(PrivacyDecision.BLOCK, ReasonCode.UNSUPPORTED_FORMAT)
            return
        file_parts = 0
        for part in message.walk():
            if part.is_multipart():
                continue
            filename = part.get_filename()
            if filename is not None:
                file_parts += 1
                if not _MULTIPART_FILENAME_RE.fullmatch(filename.strip()):
                    require(
                        PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT
                    )
                continue
            if (part.get_content_disposition() or "").lower() == "file":
                require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)
                continue
            # Every non-file part (Whisper ``prompt``, custom fields, ...) is
            # still independently scanned for secrets, canaries, marks, paths.
            try:
                part_payload = part.get_payload(decode=True)
            except Exception:
                require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)
                continue
            part_bytes = part_payload if isinstance(part_payload, bytes) else b""
            self._scan_text(
                part_bytes.decode("utf-8", errors="replace"), canaries, require
            )
        if file_parts == 0:
            require(PrivacyDecision.BLOCK, ReasonCode.PAYLOAD_MISMATCH)

    # ------------------------------------------------------------------ policy checks
    def _check_artifact_refs(
        self,
        payload: ImmutableOutboundPayload,
        require: Callable[..., None],
    ) -> None:
        for artifact in payload.artifact_refs:
            if artifact.policy_fingerprint != self.policy_engine.policy_fingerprint:
                require(PrivacyDecision.BLOCK, ReasonCode.STALE_POLICY)

    def _check_destination(
        self,
        payload: ImmutableOutboundPayload,
        require: Callable[..., None],
    ) -> None:
        if not self.config.allow_unapproved_destinations:
            try:
                self.policy_engine.normalize_and_check_destination(
                    payload.normalized_url,
                    model_id=payload.model_id,
                    purpose=payload.purpose,
                    destination_id=payload.destination_id,
                )
            except PrivacyPolicyError as exc:
                codes = exc.reason_codes or (ReasonCode.UNAPPROVED_DESTINATION,)
                require(PrivacyDecision.BLOCK, *codes)

    def _check_authorization(
        self,
        payload: ImmutableOutboundPayload,
        authorization: AuthorizationRecord | None,
        source_classification: SourceClassification,
        require: Callable[..., None],
    ) -> None:
        if source_classification == SourceClassification.UNKNOWN:
            # ``owner``/``org_admin``/``user_confirmed`` can never turn an
            # unclassified source into an ALLOW: unknown is always at least
            # REVIEW (P1-3), independent of who granted the authorization.
            require(
                PrivacyDecision.REVIEW, ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN
            )
        if authorization is None:
            if self.config.require_authorization:
                require(PrivacyDecision.LOCAL_ONLY, ReasonCode.AUTHORIZATION_MISSING)
            return
        if payload.job_id and authorization.job_id and authorization.job_id != payload.job_id:
            require(PrivacyDecision.BLOCK, ReasonCode.AUTHORIZATION_MISSING)
        if authorization.revoked_at_utc:
            require(PrivacyDecision.BLOCK, ReasonCode.AUTHORIZATION_REVOKED)
            return
        expires = _parse_utc(authorization.expires_at_utc)
        issued = _parse_utc(authorization.issued_at_utc)
        now = self._clock()
        if expires is None or expires <= now or (issued is not None and issued > now):
            require(PrivacyDecision.REVIEW, ReasonCode.APPROVAL_EXPIRED)
        if authorization.grantor_role == "user_confirmed" and source_classification in {
            SourceClassification.UNKNOWN,
            SourceClassification.PROTECTED_THIRD_PARTY,
            SourceClassification.SECRET_BODY,
        }:
            require(PrivacyDecision.BLOCK, ReasonCode.PROTECTED_MARK)
        if authorization.allowed_purposes and payload.purpose not in authorization.allowed_purposes:
            require(PrivacyDecision.LOCAL_ONLY, ReasonCode.AUTHORIZATION_MISSING)
        if (
            authorization.allowed_destination_ids
            and payload.destination_id not in authorization.allowed_destination_ids
        ):
            require(PrivacyDecision.REVIEW, ReasonCode.UNAPPROVED_DESTINATION)


def require_allow(validation: ValidationResult) -> None:
    """Raise when a validation did not produce ``ALLOW``; gateway uses this before signing."""
    if validation.decision != PrivacyDecision.ALLOW:
        raise PrivacyValidationError(
            f"candidate validation returned {validation.decision.value}",
            reason_codes=validation.reason_codes,
            decision=validation.decision,
        )


__all__ = ["VALIDATOR_VERSION", "PrivacyValidator", "require_allow"]
