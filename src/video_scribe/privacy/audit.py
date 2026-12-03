"""Minimal, secret-free Privacy Shield audit trail (PR-013 / PR-019)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from video_scribe.config import PrivacyAuditConfig
from video_scribe.privacy.models import PrivacyDecision
from video_scribe.schemas.privacy import RequestPurpose
from video_scribe.state.store import JobStore

AUDIT_EVENT_TYPES: tuple[str, ...] = (
    "INSPECT",
    "VALIDATE",
    "APPROVE",
    "DISPATCH",
    "COMMITTED",
    "DENY",
    "REVOKE",
    "RESTORE",
    "UNKNOWN_REQUEST_OUTCOME",
)

_REDACTION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b"), "[REDACTED:OPENAI_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:AWS_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED:GITHUB_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED:SLACK_TOKEN]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"),
        "[REDACTED:JWT]",
    ),
    (
        re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
        r"\1 [REDACTED:TOKEN]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret|password|token)\s*[:=]\s*[\"']?[^\s\"',}]{4,}"
        ),
        r"\1=[REDACTED:SECRET]",
    ),
)


def redact_secrets_from_text(text: str, *, max_chars: int | None = None) -> str:
    """Return ``text`` with credentials/PEM/JWT/token literals masked."""
    redacted = str(text or "")
    for pattern, replacement in _REDACTION_RULES:
        redacted = pattern.sub(replacement, redacted)
    if max_chars is not None and len(redacted) > max_chars:
        redacted = redacted[: max(0, max_chars - 3)] + "..."
    return redacted


def redact_secrets_from_mapping(value: Any, *, max_chars: int | None = None) -> Any:
    """Recursively redact string values inside a JSON-like structure."""
    if isinstance(value, str):
        return redact_secrets_from_text(value, max_chars=max_chars)
    if isinstance(value, dict):
        return {
            redact_secrets_from_text(str(key)): redact_secrets_from_mapping(
                item, max_chars=max_chars
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_secrets_from_mapping(item, max_chars=max_chars) for item in value]
    return value


class PrivacyAuditLogger:
    """Append minimal audit events to ``JobStore`` without ever storing payload bodies."""

    def __init__(
        self,
        store: JobStore,
        *,
        config: PrivacyAuditConfig | None = None,
    ) -> None:
        self.store = store
        self.config = config or PrivacyAuditConfig()

    def record(
        self,
        *,
        job_id: str,
        event_type: str,
        policy_fingerprint: str,
        decision: PrivacyDecision | str | None = None,
        purpose: RequestPurpose | str | None = None,
        destination_id: str | None = None,
        request_sha256: str | None = None,
        approval_id: str | None = None,
        reason_codes: Sequence[Any] = (),
    ) -> str:
        if not self.config.enabled:
            return ""
        normalized = str(event_type).upper()
        if normalized not in AUDIT_EVENT_TYPES:
            raise ValueError(f"unsupported privacy audit event type {event_type!r}")
        decision_value = _enum_value(decision)
        purpose_value = _enum_value(purpose)
        codes = [_enum_value(code) for code in reason_codes if code is not None]
        return self.store.append_privacy_audit_event(
            job_id=job_id,
            event_type=normalized,
            policy_fingerprint=policy_fingerprint,
            decision=decision_value,
            purpose=purpose_value,
            destination_id=destination_id,
            request_sha256=request_sha256,
            approval_id=approval_id,
            reason_codes=[code for code in codes if code is not None],
        )


def _enum_value(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


def build_job_audit_summary(store: JobStore, job_id: str) -> dict[str, Any]:
    """Build a redacted, counts-only audit summary for a privacy job."""
    events = store.list_privacy_audit_events(job_id)
    counts: dict[str, int] = {}
    decisions: dict[str, int] = {}
    for event in events:
        event_type = str(event.get("event_type") or "")
        counts[event_type] = counts.get(event_type, 0) + 1
        decision = event.get("decision")
        if decision:
            decisions[str(decision)] = decisions.get(str(decision), 0) + 1
    job = store.load_privacy_job(job_id) or {}
    return {
        "job_id": job_id,
        "privacy_mode": job.get("privacy_mode"),
        "state": job.get("state"),
        "source_classification": job.get("source_classification"),
        "policy_fingerprint": job.get("policy_fingerprint"),
        "total_events": len(events),
        "event_counts": dict(sorted(counts.items())),
        "decision_counts": dict(sorted(decisions.items())),
        "last_event_at": events[-1]["created_at_utc"] if events else None,
        "unknown_request_outcomes": counts.get("UNKNOWN_REQUEST_OUTCOME", 0),
        "denied": counts.get("DENY", 0),
        "revoked": counts.get("REVOKE", 0),
    }


__all__ = [
    "AUDIT_EVENT_TYPES",
    "PrivacyAuditLogger",
    "build_job_audit_summary",
    "redact_secrets_from_mapping",
    "redact_secrets_from_text",
]
