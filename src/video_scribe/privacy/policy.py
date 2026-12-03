"""Deterministic Privacy Shield policy engine (ADR-10 / ADR-12).

The engine is the single place that decides local findings outcomes and that
normalizes/validates outbound destinations. It never performs I/O and never
trusts caller-supplied *normalized* URLs without re-checking them.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from urllib.parse import urlsplit

from video_scribe.config import PrivacyConfig
from video_scribe.privacy.models import PolicyEvaluation, PrivacyPolicyError
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
)

_DECISION_ORDER: dict[PrivacyDecision, int] = {
    PrivacyDecision.ALLOW: 0,
    PrivacyDecision.REVIEW: 1,
    PrivacyDecision.LOCAL_ONLY: 2,
    PrivacyDecision.BLOCK: 3,
}
_DEFAULT_PORTS = {"http": 80, "https": 443}
_RESTRICTED_SOURCES = {
    SourceClassification.UNKNOWN,
    SourceClassification.PROTECTED_THIRD_PARTY,
    SourceClassification.SECRET_BODY,
}
_HARD_BLOCK_MARKS = {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}


def _tighten(current: PrivacyDecision, candidate: PrivacyDecision) -> PrivacyDecision:
    return candidate if _DECISION_ORDER[candidate] > _DECISION_ORDER[current] else current


def _parse_utc(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class PrivacyPolicyEngine:
    """Evaluate findings/authorizations and validate destinations against one policy."""

    def __init__(
        self,
        config: PrivacyConfig | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config or PrivacyConfig()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._fingerprint = self._compute_fingerprint()
        self._destinations = tuple(self.config.approved_destinations)

    # ------------------------------------------------------------------ identity
    def _compute_fingerprint(self) -> str:
        payload = self.config.model_dump(mode="json")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @property
    def policy_fingerprint(self) -> str:
        return self._fingerprint

    @property
    def mode(self) -> PrivacyMode:
        return self.config.mode

    @property
    def is_offline(self) -> bool:
        return self.config.mode == PrivacyMode.OFFLINE

    @property
    def org_policy_locked_failure(self) -> bool:
        return bool(self.config.org_policy_locked_failure)

    @property
    def approved_destinations(self) -> tuple[ApprovedDestination, ...]:
        return self._destinations

    # ------------------------------------------------------------------ findings
    def evaluate_findings(
        self,
        findings: Sequence[PrivacyFinding],
        *,
        source_classification: SourceClassification,
        authorization: AuthorizationRecord | None = None,
        purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
        destination_id: str | None = None,
    ) -> PolicyEvaluation:
        """Return the tightest decision implied by findings, source, and authorization."""
        reasons: list[ReasonCode] = []
        decision = PrivacyDecision.ALLOW

        def require(candidate: PrivacyDecision, *codes: ReasonCode) -> None:
            nonlocal decision
            decision = _tighten(decision, candidate)
            for code in codes:
                if code not in reasons:
                    reasons.append(code)

        if self.is_offline:
            require(PrivacyDecision.BLOCK, ReasonCode.OFFLINE_MODE)
            return PolicyEvaluation(decision, tuple(reasons), self.policy_fingerprint)

        if source_classification in _RESTRICTED_SOURCES:
            require(
                PrivacyDecision.LOCAL_ONLY,
                ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN,
            )

        restricted_mark_seen = False
        for finding in findings:
            category = finding.category
            if category in _HARD_BLOCK_MARKS:
                restricted_mark_seen = True
                code = (
                    ReasonCode.SECRET_BODY
                    if category == MarkCategory.SECRET_BODY
                    else ReasonCode.PROTECTED_MARK
                )
                require(PrivacyDecision.BLOCK, code)
            elif category == MarkCategory.UNKNOWN_MARK:
                require(PrivacyDecision.LOCAL_ONLY, ReasonCode.UNKNOWN_MARK_RISK)
            if finding.policy_reason == ReasonCode.CREDENTIAL_DETECTED:
                require(PrivacyDecision.BLOCK, ReasonCode.CREDENTIAL_DETECTED)

        if authorization is not None:
            self._apply_authorization(
                authorization,
                require=require,
                source_classification=source_classification,
                findings=findings,
                purpose=purpose,
                destination_id=destination_id,
                restricted_mark_seen=restricted_mark_seen,
            )
        elif self.config.require_authorization:
            require(PrivacyDecision.LOCAL_ONLY, ReasonCode.AUTHORIZATION_MISSING)
        else:
            require(self.config.default_decision)

        return PolicyEvaluation(decision, tuple(reasons), self.policy_fingerprint)

    def _apply_authorization(
        self,
        authorization: AuthorizationRecord,
        *,
        require: Callable[..., None],
        source_classification: SourceClassification,
        findings: Sequence[PrivacyFinding],
        purpose: RequestPurpose,
        destination_id: str | None,
        restricted_mark_seen: bool,
    ) -> None:
        now = self._clock()
        if authorization.revoked_at_utc:
            require(PrivacyDecision.BLOCK, ReasonCode.AUTHORIZATION_REVOKED)
            return
        expires = _parse_utc(authorization.expires_at_utc)
        issued = _parse_utc(authorization.issued_at_utc)
        if expires is None or expires <= now or (issued is not None and issued > now):
            require(PrivacyDecision.REVIEW, ReasonCode.APPROVAL_EXPIRED)
            return
        if authorization.grantor_role == "user_confirmed" and (
            restricted_mark_seen or source_classification in _RESTRICTED_SOURCES
        ):
            require(PrivacyDecision.BLOCK, ReasonCode.PROTECTED_MARK)
        if (
            authorization.allowed_purposes
            and purpose not in authorization.allowed_purposes
        ):
            require(PrivacyDecision.LOCAL_ONLY, ReasonCode.AUTHORIZATION_MISSING)
        if (
            destination_id is not None
            and authorization.allowed_destination_ids
            and destination_id not in authorization.allowed_destination_ids
        ):
            require(PrivacyDecision.REVIEW, ReasonCode.UNAPPROVED_DESTINATION)
        if authorization.allowed_categories:
            for finding in findings:
                if finding.category not in authorization.allowed_categories:
                    require(PrivacyDecision.REVIEW, ReasonCode.AUTHORIZATION_MISSING)
                    break

    # ------------------------------------------------------------------ destination
    def normalize_and_check_destination(
        self,
        url: str,
        *,
        model_id: str,
        purpose: RequestPurpose,
        destination_id: str | None = None,
    ) -> tuple[str, ApprovedDestination]:
        """Normalize ``url`` and return it only if it matches an approved destination."""
        scheme, host, port, path = _split_and_normalize(url)
        if self.is_offline:
            destination = self._match_destination(
                destination_id, scheme, host, port, path, require_local=True
            )
            return _canonical_url(scheme, host, port, path), destination

        destination = self._match_destination(
            destination_id, scheme, host, port, path, require_local=False
        )
        if destination.require_tls and scheme != "https":
            raise PrivacyPolicyError(
                "destination requires TLS", reason_codes=(ReasonCode.NETWORK_POLICY_VIOLATION,)
            )
        if destination.allowed_models and model_id not in destination.allowed_models:
            raise PrivacyPolicyError(
                f"model {model_id!r} is not approved for {destination.destination_id}",
                reason_codes=(ReasonCode.UNAPPROVED_DESTINATION,),
            )
        if destination.allowed_purposes and purpose not in destination.allowed_purposes:
            raise PrivacyPolicyError(
                f"purpose {purpose.value!r} is not approved for {destination.destination_id}",
                reason_codes=(ReasonCode.UNAPPROVED_DESTINATION,),
            )
        return _canonical_url(scheme, host, port, path), destination

    def _match_destination(
        self,
        destination_id: str | None,
        scheme: str,
        host: str,
        port: int,
        path: str,
        *,
        require_local: bool,
    ) -> ApprovedDestination:
        candidates: list[ApprovedDestination] = []
        for destination in self._destinations:
            if destination_id is not None and destination.destination_id != destination_id:
                continue
            if destination.scheme != scheme or destination.host.lower() != host:
                continue
            expected_port = int(destination.port or _DEFAULT_PORTS[destination.scheme])
            if expected_port != port:
                continue
            if not _path_prefix_matches(path, destination.path_prefix):
                continue
            if require_local and destination.trust_class != (
                DestinationTrustClass.LOCAL_TRUSTED_RUNTIME
            ):
                continue
            candidates.append(destination)
        if not candidates:
            reason = (
                ReasonCode.OFFLINE_MODE if require_local else ReasonCode.UNAPPROVED_DESTINATION
            )
            message = (
                "offline mode only permits LOCAL_TRUSTED_RUNTIME destinations"
                if require_local
                else f"destination {host}:{port}{path} is not on the approved whitelist"
            )
            raise PrivacyPolicyError(message, reason_codes=(reason,))
        candidates.sort(key=lambda item: (-len(item.path_prefix), item.destination_id))
        return candidates[0]

    def destination_for_id(self, destination_id: str) -> ApprovedDestination | None:
        for destination in self._destinations:
            if destination.destination_id == destination_id:
                return destination
        return None


def _split_and_normalize(url: str) -> tuple[str, str, int, str]:
    """Strictly split a URL, rejecting userinfo/query/fragment/dot/double-slash tricks."""
    text = str(url or "").strip()
    if not text or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in text):
        raise _url_error("URL is empty or contains whitespace/control characters")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise _url_error("URL scheme must be http or https")
    if "@" in parsed.netloc:
        raise _url_error("URL must not contain userinfo credentials")
    if parsed.query or parsed.fragment:
        raise _url_error("URL must not contain a query string or fragment")
    if parsed.username is not None or parsed.password is not None:
        raise _url_error("URL must not contain userinfo credentials")
    host = (parsed.hostname or "").lower()
    if not host:
        raise _url_error("URL must contain a host")
    try:
        port = int(parsed.port or _DEFAULT_PORTS[scheme])
    except ValueError as exc:
        raise _url_error("URL port is invalid") from exc
    path = parsed.path or "/"
    if "\\" in path or "//" in path:
        raise _url_error("URL path must not contain backslashes or empty segments")
    if any(segment in (".", "..") for segment in path.split("/")):
        raise _url_error("URL path must not contain dot-segments")
    return scheme, host, port, path


def _url_error(message: str) -> PrivacyPolicyError:
    return PrivacyPolicyError(message, reason_codes=(ReasonCode.NETWORK_POLICY_VIOLATION,))


def _path_prefix_matches(path: str, prefix: str) -> bool:
    if prefix in ("", "/"):
        return True
    clean = prefix.rstrip("/")
    return path == clean or path.startswith(clean + "/")


def _canonical_url(scheme: str, host: str, port: int, path: str) -> str:
    default = _DEFAULT_PORTS[scheme]
    authority = host if port == default else f"{host}:{port}"
    return f"{scheme}://{authority}{path or '/'}"


__all__ = ["PrivacyPolicyEngine"]
