"""Deterministic Privacy Shield policy engine (ADR-10 / ADR-12).

The engine is the single place that decides local findings outcomes and that
normalizes/validates outbound destinations. It never performs I/O and never
trusts caller-supplied *normalized* URLs without re-checking them.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from video_scribe.config import PrivacyConfig, _clamp_non_media_profile_flags
from video_scribe.privacy._shared import parse_utc_timestamp as _parse_utc
from video_scribe.privacy._shared import tighten_decision as _tighten
from video_scribe.privacy.models import PolicyEvaluation, PrivacyPolicyError
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    ProcessingProfile,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
)

_DEFAULT_PORTS = {"http": 80, "https": 443}
_RESTRICTED_SOURCES = {
    SourceClassification.UNKNOWN,
    SourceClassification.PROTECTED_THIRD_PARTY,
    SourceClassification.SECRET_BODY,
}
_HARD_BLOCK_MARKS = {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}
_LOW_CONFIDENCE_REASONS = {
    ReasonCode.LOW_CONFIDENCE,
    ReasonCode.CONTENT_LOSS,
    ReasonCode.DETECTOR_UNAVAILABLE,
    ReasonCode.UNSUPPORTED_FORMAT,
}
_ORG_RULE_PREFIX = "privacy.semantic.org_rule."


def _org_rule_id(detector_id: str) -> str | None:
    marker = detector_id.find(_ORG_RULE_PREFIX)
    if marker < 0:
        return None
    rule_id = detector_id[marker + len(_ORG_RULE_PREFIX) :].strip()
    return rule_id or None


class PrivacyPolicyEngine:
    """Evaluate findings/authorizations and validate destinations against one policy."""

    def __init__(
        self,
        config: PrivacyConfig | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = _clamp_non_media_profile_flags(config or PrivacyConfig())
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

        if self.config.effective_processing_profile == ProcessingProfile.LOCAL_ONLY:
            require(PrivacyDecision.LOCAL_ONLY, ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE)
            return PolicyEvaluation(decision, tuple(reasons), self.policy_fingerprint)

        if source_classification in _RESTRICTED_SOURCES:
            require(
                PrivacyDecision.LOCAL_ONLY,
                ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN,
            )

        restricted_mark_seen = False
        rules_by_id = {
            rule.rule_id: rule for rule in self.config.semantic.custom_rules
        }
        min_confidence = self.config.semantic.min_confidence_for_auto_redact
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

            rule_id = _org_rule_id(finding.detector_id)
            rule = rules_by_id.get(rule_id) if rule_id else None
            if rule is not None and rule.decision_floor is not None:
                codes = (rule.policy_reason,) if rule.policy_reason else ()
                require(rule.decision_floor, *codes)

            if finding.policy_reason in _LOW_CONFIDENCE_REASONS:
                require(PrivacyDecision.REVIEW, finding.policy_reason)
            if finding.confidence is not None and finding.confidence < min_confidence:
                require(PrivacyDecision.REVIEW, ReasonCode.LOW_CONFIDENCE)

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
    formatted_host = f"[{host}]" if ":" in host else host
    authority = formatted_host if port == default else f"{formatted_host}:{port}"
    return f"{scheme}://{authority}{path or '/'}"


def _load_active_org_policy() -> PrivacyConfig | None:
    from video_scribe.config import _fail_closed_privacy_config
    from video_scribe.privacy.governance import load_active_org_policy_with_status

    policy, status = load_active_org_policy_with_status()
    if status.locked_failure:
        return _fail_closed_privacy_config()
    return policy


def resolve_effective_job_privacy_config(
    store: Any,
    job_id: str,
    configured: PrivacyConfig,
) -> PrivacyConfig:
    """Hydrate persisted job privacy state so privacy jobs can never silently downgrade."""
    from video_scribe.config import tighten_with_org_policy

    persisted = store.load_privacy_job(job_id) if hasattr(store, "load_privacy_job") else None
    merged_doc = None
    if hasattr(store, "load_merged_document"):
        try:
            merged_doc = store.load_merged_document()
        except Exception:
            merged_doc = None
    has_privacy_dir = bool(getattr(store, "work_dir", None)) and (
        store.work_dir / "privacy"
    ).is_dir()
    has_persisted_privacy = (
        persisted is not None
        or (merged_doc is not None and merged_doc.privacy_view is not None)
        or has_privacy_dir
    )
    locked = _load_active_org_policy()

    if not has_persisted_privacy:
        if locked is not None:
            return tighten_with_org_policy(configured, locked)
        return configured

    stored_cfg: PrivacyConfig | None = None
    if isinstance(persisted, Mapping):
        snapshot = persisted.get("policy_snapshot")
        if isinstance(snapshot, Mapping) and snapshot:
            try:
                raw_snapshot = dict(snapshot)
                # v0.5.0 legacy OFFLINE snapshots stored default allow_authorized_figure_crops=True
                # without an explicit B/C/D processing_profile; normalize before validation so
                # persisted offline jobs hydrate cleanly without losing approved_destinations.
                if (
                    str(raw_snapshot.get("mode", "")).lower() == PrivacyMode.OFFLINE.value
                    and str(
                        raw_snapshot.get("processing_profile") or "sanitized_media"
                    ).lower()
                    == "sanitized_media"
                ):
                    raw_proj = raw_snapshot.get("projection")
                    if isinstance(raw_proj, Mapping) and raw_proj.get(
                        "allow_authorized_figure_crops"
                    ):
                        proj_copy = dict(raw_proj)
                        proj_copy["allow_authorized_figure_crops"] = False
                        raw_snapshot["projection"] = proj_copy
                stored_cfg = PrivacyConfig.model_validate(raw_snapshot).model_copy(
                    update={"enabled": True}
                )
            except Exception:
                stored_cfg = None
        if stored_cfg is None:
            stored_cfg = PrivacyConfig.strict_default()
            raw_mode = persisted.get("privacy_mode")
            if isinstance(raw_mode, str):
                try:
                    stored_cfg = stored_cfg.model_copy(update={"mode": PrivacyMode(raw_mode)})
                except ValueError:
                    pass
    if stored_cfg is None:
        stored_cfg = PrivacyConfig.strict_default()

    effective = (
        tighten_with_org_policy(configured, stored_cfg)
        if configured.enabled
        else stored_cfg
    )
    if locked is not None:
        effective = tighten_with_org_policy(effective, locked)
    return effective


def load_active_job_authorization(
    store: Any,
    job_id: str,
    *,
    clock: Callable[[], datetime] | None = None,
) -> AuthorizationRecord | None:
    """Return the latest non-revoked, unexpired persisted authorization for ``job_id``."""
    now = (clock or (lambda: datetime.now(UTC)))()
    if not hasattr(store, "session"):
        return None
    try:
        with store.session() as connection:
            rows = connection.execute(
                "SELECT payload_json, revoked_at_utc FROM privacy_authorizations "
                "WHERE job_id = ? ORDER BY issued_at_utc DESC, authorization_id DESC",
                (job_id,),
            ).fetchall()
    except Exception:
        return None
    for row in rows:
        if row["revoked_at_utc"]:
            continue
        try:
            record = AuthorizationRecord.model_validate_json(str(row["payload_json"]))
        except Exception:
            continue
        if record.revoked_at_utc:
            continue
        expires = _parse_utc(record.expires_at_utc)
        issued = _parse_utc(record.issued_at_utc)
        if expires is None or expires <= now or (issued is not None and issued > now):
            continue
        return record
    return None


__all__ = [
    "PrivacyPolicyEngine",
    "load_active_job_authorization",
    "resolve_effective_job_privacy_config",
]
