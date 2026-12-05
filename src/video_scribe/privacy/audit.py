"""Minimal, secret-free Privacy Shield audit trail (PR-013 / PR-019)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from video_scribe.config import PrivacyAuditConfig
from video_scribe.privacy.governance import resolve_identity_trust_tier
from video_scribe.privacy.models import PrivacyDecision
from video_scribe.privacy.retention import STORAGE_ERASURE_DISCLAIMER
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
    "EXPIRE",
    "CLEANUP",
)

_PATH_REDACTION = "[REDACTED:PATH]"
_PATH_REDACTION_RULES: tuple[re.Pattern[str], ...] = (
    re.compile(r"file://[^\s\"'<>|]+"),
    re.compile(r"\\\\[^\s\"'<>|]+"),
    re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|]*"),
    re.compile(
        r"(?<![A-Za-z0-9_])/(?:Users|home|tmp|var|etc|root|opt|private|mnt|data|srv|Volumes)/"
        r"[^\s\"'<>|]*"
    ),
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


_EMPTY_DISCLOSURE_BUDGET: dict[str, int] = {
    "disclosed_requests": 0,
    "disclosed_blocks": 0,
    "disclosed_chars": 0,
    "disclosed_tokens_est": 0,
    "reserved_requests": 0,
    "task_count": 0,
}


def _disclosure_budget_summary(store: JobStore, job_id: str) -> dict[str, int]:
    """Aggregate the SQLite v7 disclosure budget without exposing plaintext."""
    state_db = getattr(store, "state_db_path", None)
    if state_db is None:
        work_dir = getattr(store, "work_dir", None)
        if work_dir is None:
            return dict(_EMPTY_DISCLOSURE_BUDGET)
        state_db = work_dir / "state.db"
    state_db = state_db if isinstance(state_db, Path) else Path(state_db)
    if not state_db.is_file():
        return dict(_EMPTY_DISCLOSURE_BUDGET)
    block_ids: set[str] = set()
    totals = dict(_EMPTY_DISCLOSURE_BUDGET)
    try:
        connection = sqlite3.connect(f"{state_db.resolve().as_uri()}?mode=ro", uri=True)
    except (sqlite3.Error, ValueError, OSError):
        return dict(_EMPTY_DISCLOSURE_BUDGET)
    try:
        rows = connection.execute(
            "SELECT blocks_sent, chars_sent, tokens_est_sent, "
            "disclosed_block_ids_json, requests_sent, reserved_requests "
            "FROM privacy_disclosure_state WHERE job_id = ?",
            (job_id,),
        ).fetchall()
    except sqlite3.Error:
        return dict(_EMPTY_DISCLOSURE_BUDGET)
    finally:
        connection.close()
    for (
        blocks_sent,
        chars_sent,
        tokens_est_sent,
        disclosed_block_ids_json,
        requests_sent,
        reserved_requests,
    ) in rows:
        totals["task_count"] += 1
        totals["disclosed_requests"] += int(requests_sent or 0)
        totals["disclosed_chars"] += int(chars_sent or 0)
        totals["disclosed_tokens_est"] += int(tokens_est_sent or 0)
        totals["reserved_requests"] += int(reserved_requests or 0)
        if disclosed_block_ids_json:
            try:
                decoded = json.loads(str(disclosed_block_ids_json))
            except (TypeError, ValueError):
                decoded = None
            if isinstance(decoded, list):
                block_ids.update(str(item) for item in decoded)
            else:
                totals["disclosed_blocks"] += int(blocks_sent or 0)
        else:
            totals["disclosed_blocks"] += int(blocks_sent or 0)
    if block_ids:
        totals["disclosed_blocks"] += len(block_ids)
    return totals


def build_job_audit_summary(
    store: JobStore, job_id: str, *, org_policy_status: Any = None
) -> dict[str, Any]:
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
        "identity_trust_tier": resolve_identity_trust_tier(org_policy_status).value,
        "disclosure_budget_summary": _disclosure_budget_summary(store, job_id),
        "storage_erasure_note": STORAGE_ERASURE_DISCLAIMER,
    }


def _scrub_local_paths(text: str) -> str:
    """Mask local filesystem paths so audit exports never leak host layout."""
    scrubbed = str(text or "")
    for pattern in _PATH_REDACTION_RULES:
        scrubbed = pattern.sub(_PATH_REDACTION, scrubbed)
    return scrubbed


def _scrub_export_value(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_local_paths(redact_secrets_from_text(value))
    if isinstance(value, dict):
        return {
            _scrub_local_paths(redact_secrets_from_text(str(key))): _scrub_export_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_export_value(item) for item in value]
    return value


def sanitize_audit_export_payload(value: Any, *, max_chars: int | None = None) -> Any:
    """Recursively redact secrets and local filesystem paths from export data."""
    sanitized = _scrub_export_value(value)
    if max_chars is not None:
        return _truncate_export_value(sanitized, max_chars)
    return sanitized


def _truncate_export_value(value: Any, max_chars: int) -> Any:
    if isinstance(value, str):
        return redact_secrets_from_text(value, max_chars=max_chars)
    if isinstance(value, dict):
        return {
            key: _truncate_export_value(item, max_chars) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_truncate_export_value(item, max_chars) for item in value]
    return value


def _parse_export_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _counts(values: Sequence[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def _authorization_summary(
    authorizations: Sequence[dict[str, Any]], now: datetime
) -> dict[str, Any]:
    active = 0
    expired = 0
    revoked = 0
    grantor_roles: list[str] = []
    for authorization in authorizations:
        role = str(authorization.get("grantor_role") or "")
        if role:
            grantor_roles.append(role)
        if authorization.get("revoked_at_utc"):
            revoked += 1
            continue
        expires = _parse_export_utc(authorization.get("expires_at_utc"))
        if expires is None or expires <= now:
            expired += 1
        else:
            active += 1
    return {
        "total": len(authorizations),
        "active": active,
        "expired": expired,
        "revoked": revoked,
        "grantor_roles": _counts(grantor_roles),
    }


def _approval_summary(approvals: Sequence[dict[str, Any]]) -> dict[str, Any]:
    states: list[str] = []
    destinations: list[str] = []
    for approval in approvals:
        states.append(str(approval.get("dispatch_state") or ""))
        destination = approval.get("destination_id")
        if destination:
            destinations.append(str(destination))
    return {
        "total": len(approvals),
        "dispatch_state_counts": _counts([state for state in states if state]),
        "destination_ids": sorted(set(destinations)),
    }


def _org_policy_export(org_policy_status: Any) -> dict[str, Any]:
    if org_policy_status is None:
        return {"present": False}
    source = getattr(org_policy_status, "source", None)
    return {
        "present": True,
        "source": str(getattr(source, "value", source or "")),
        "locked": bool(getattr(org_policy_status, "locked", False)),
        "locked_failure": bool(getattr(org_policy_status, "locked_failure", False)),
        "integrity_pinned": bool(getattr(org_policy_status, "integrity_pinned", False)),
        "sha256": getattr(org_policy_status, "sha256", None),
        "policy_fingerprint": getattr(org_policy_status, "policy_fingerprint", None),
        "error_code": getattr(org_policy_status, "error_code", None),
    }


def _retention_export(job: dict[str, Any]) -> dict[str, Any]:
    snapshot = job.get("policy_snapshot") or {}
    retention = snapshot.get("retention") if isinstance(snapshot, dict) else None
    if not isinstance(retention, dict):
        return {}
    return {
        "z0_retention_days": retention.get("z0_retention_days"),
        "z1_retention_days": retention.get("z1_retention_days"),
        "keep_audit_events": retention.get("keep_audit_events"),
    }


def _event_export(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_type": event.get("event_type"),
        "decision": event.get("decision"),
        "purpose": event.get("purpose"),
        "destination_id": event.get("destination_id"),
        "policy_fingerprint": event.get("policy_fingerprint"),
        "request_sha256": event.get("request_sha256"),
        "approval_id": event.get("approval_id"),
        "reason_codes": list(event.get("reason_codes") or ()),
        "created_at_utc": event.get("created_at_utc"),
    }


def _markdown_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _render_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# Privacy Audit Summary",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema version | {_markdown_cell(summary['schema_version'])} |",
        f"| Exported at (UTC) | {_markdown_cell(summary['exported_at_utc'])} |",
        f"| Job ID | {_markdown_cell(summary['job_id'])} |",
        f"| Privacy mode | {_markdown_cell(summary['privacy_mode'])} |",
        f"| State | {_markdown_cell(summary['state'])} |",
        f"| Source classification | {_markdown_cell(summary['source_classification'])} |",
        f"| Policy fingerprint | {_markdown_cell(summary['policy_fingerprint'])} |",
        f"| Identity trust tier | {_markdown_cell(summary['identity_trust_tier'])} |",
        "",
        "## Event counts",
        "",
        "| Event type | Count |",
        "| --- | --- |",
    ]
    for event_type, count in summary["event_counts"].items():
        lines.append(f"| {_markdown_cell(event_type)} | {count} |")
    if not summary["event_counts"]:
        lines.append("| (none) | 0 |")
    lines.extend(
        [
            "",
            "## Decision counts",
            "",
            "| Decision | Count |",
            "| --- | --- |",
        ]
    )
    for decision, count in summary["decision_counts"].items():
        lines.append(f"| {_markdown_cell(decision)} | {count} |")
    if not summary["decision_counts"]:
        lines.append("| (none) | 0 |")
    lines.extend(
        [
            "",
            "## Authorizations",
            "",
            f"- Total: {summary['authorization_summary']['total']}",
            f"- Active: {summary['authorization_summary']['active']}",
            f"- Expired: {summary['authorization_summary']['expired']}",
            f"- Revoked: {summary['authorization_summary']['revoked']}",
            "",
            "## Approvals",
            "",
            f"- Total: {summary['approval_summary']['total']}",
        ]
    )
    for state, count in summary["approval_summary"]["dispatch_state_counts"].items():
        lines.append(f"- {_markdown_cell(state)}: {count}")
    destinations = summary["approval_summary"]["destination_ids"]
    if destinations:
        lines.append(f"- Destination IDs: {', '.join(_markdown_cell(d) for d in destinations)}")
    events = summary.get("events")
    if events:
        lines.extend(
            [
                "",
                "## Events",
                "",
                "| Created at (UTC) | Event | Decision | Purpose | Destination | Reason codes |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for event in events:
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(cell)
                    for cell in (
                        event.get("created_at_utc"),
                        event.get("event_type"),
                        event.get("decision"),
                        event.get("purpose"),
                        event.get("destination_id"),
                        ", ".join(str(code) for code in event.get("reason_codes") or ()),
                    )
                )
                + " |"
            )
    lines.extend(["", "## Limitation", "", summary["limitation_statement"], ""])
    return "\n".join(lines)


def export_job_audit_summary(
    store: JobStore,
    job_id: str,
    *,
    format: Literal["json", "markdown"] = "json",
    include_events: bool = True,
    org_policy_status: Any = None,
    clock: Callable[[], datetime] | None = None,
) -> tuple[dict[str, Any], str]:
    """Build a body-free, secret-free audit export for ``job_id``."""
    store.expire_stale_privacy_approvals(job_id, clock=clock)
    now = clock() if clock is not None else datetime.now(UTC)
    job = store.load_privacy_job(job_id) or {}
    events = store.list_privacy_audit_events(job_id)
    event_types = [str(event.get("event_type") or "") for event in events]
    decisions = [str(event.get("decision") or "") for event in events if event.get("decision")]
    summary: dict[str, Any] = {
        "schema_version": "1.0",
        "exported_at_utc": now.astimezone(UTC).isoformat(timespec="seconds"),
        "job_id": job_id,
        "privacy_mode": job.get("privacy_mode"),
        "state": job.get("state"),
        "source_classification": job.get("source_classification"),
        "policy_fingerprint": job.get("policy_fingerprint"),
        "org_policy": _org_policy_export(org_policy_status),
        "identity_trust_tier": resolve_identity_trust_tier(org_policy_status).value,
        "disclosure_budget_summary": _disclosure_budget_summary(store, job_id),
        "storage_erasure_note": STORAGE_ERASURE_DISCLAIMER,
        "event_counts": _counts([event for event in event_types if event]),
        "decision_counts": _counts(decisions),
        "authorization_summary": _authorization_summary(
            store.list_privacy_authorizations(job_id), now
        ),
        "approval_summary": _approval_summary(store.list_privacy_approvals(job_id)),
        "retention_policy": _retention_export(job),
        "limitation_statement": (
            "PR-020: audit exports contain metadata only; payload bodies, decryption "
            "keys and local filesystem paths are never included. Secure deletion is "
            "best-effort on SSD, copy-on-write and journaling filesystems."
        ),
    }
    if include_events:
        summary["events"] = sanitize_audit_export_payload(
            [_event_export(event) for event in events]
        )
    summary = sanitize_audit_export_payload(summary)
    if format == "json":
        rendered = json.dumps(summary, indent=2, sort_keys=True)
    elif format == "markdown":
        rendered = _render_markdown(summary)
    else:
        raise ValueError(f"unsupported audit export format {format!r}")
    return summary, rendered


__all__ = [
    "AUDIT_EVENT_TYPES",
    "PrivacyAuditLogger",
    "build_job_audit_summary",
    "export_job_audit_summary",
    "redact_secrets_from_mapping",
    "redact_secrets_from_text",
    "sanitize_audit_export_payload",
]
