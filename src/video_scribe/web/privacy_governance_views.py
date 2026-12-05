"""Organization governance, retention, and audit surfaces for the Privacy Center.

This module is the single place where HTTP-facing payloads are sanitized and
where local retention/audit operations are assembled.  It performs local file
I/O only; no function here issues a network request.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from video_scribe.config import (
    PrivacyConfig,
    _clamp_non_media_profile_flags,
    _tightest_processing_profile,
)
from video_scribe.privacy.audit import export_job_audit_summary
from video_scribe.privacy.governance import (
    IDENTITY_TRUST_NOTE,
    load_active_org_policy_with_status,
    resolve_identity_trust_tier,
)
from video_scribe.privacy.retention import (
    STORAGE_ERASURE_DISCLAIMER,
    run_job_retention_cleanup,
    run_work_root_retention_cleanup,
)
from video_scribe.schemas.privacy import ProcessingProfile
from video_scribe.state.store import JobStore
from video_scribe.web.job_models import _validate_studio_job_id

SAFE_POLICY_OVERRIDE_KEYS = frozenset(
    {
        "enabled",
        "mode",
        "processing_profile",
        "watermark_attenuation",
        "default_decision",
        "checks",
        "semantic",
        "pseudonymization",
        "projection",
        "audit",
        "retention",
    }
)

FORBIDDEN_POLICY_OVERRIDE_KEYS = frozenset(
    {
        "proxy",
        "proxy_url",
        "ca_bundle_path",
        "approved_destinations",
        "org_policy_locked_failure",
        "allow_original_upload",
        "allow_raw_audio_upload",
        "allow_external_tools",
        "allow_unapproved_destinations",
        "logo_template_paths",
        "trust_env",
    }
)

_SAFE_SEMANTIC_KEYS = frozenset(
    {
        "company_names",
        "person_names",
        "project_codes",
        "internal_domains",
        "custom_terms",
        "high_sensitivity_terms",
        "custom_rules",
        "enabled_languages",
        "min_confidence_for_auto_redact",
        "max_body_overlap_ratio",
    }
)

_AUDIT_FORMATS: dict[
    str, tuple[Literal["json", "markdown"], str, str]
] = {
    "json": ("json", "application/json; charset=utf-8", ".json"),
    "md": ("markdown", "text/markdown; charset=utf-8", ".md"),
    "markdown": ("markdown", "text/markdown; charset=utf-8", ".md"),
}


def _safe_semantic(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(key): item
        for key, item in value.items()
        if isinstance(key, str) and key in _SAFE_SEMANTIC_KEYS
    }


def sanitize_http_privacy_overrides(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Return only the fields an unauthenticated HTTP client may change."""
    if not isinstance(raw, Mapping):
        return {}
    semantic = raw.get("semantic")
    if "logo_template_paths" in raw or (
        isinstance(semantic, Mapping) and "logo_template_paths" in semantic
    ):
        raise ValueError("policy_overrides may not change logo_template_paths")
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or key not in SAFE_POLICY_OVERRIDE_KEYS:
            continue
        if key == "semantic":
            safe = _safe_semantic(value)
            if safe:
                cleaned[key] = safe
            continue
        cleaned[key] = value
    return cleaned


_PRIVACY_SUBMISSION_KEYS = (
    "privacy_mode",
    "privacy_policy",
    "processing_profile",
    "watermark_attenuation",
)


def extract_privacy_submission_options(
    raw: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return every privacy key from a submission payload or stored options."""
    if not isinstance(raw, Mapping):
        return dict.fromkeys(_PRIVACY_SUBMISSION_KEYS)
    return {key: raw.get(key) for key in _PRIVACY_SUBMISSION_KEYS}


def tighten_processing_profile(
    config: PrivacyConfig, processing_profile: str | ProcessingProfile | None
) -> PrivacyConfig:
    """Monotonically apply a requested processing profile (never downgrades)."""
    if processing_profile is None or processing_profile == "":
        return config
    try:
        requested = ProcessingProfile(str(processing_profile).strip().lower())
    except ValueError as exc:
        raise ValueError(
            f"Invalid processing profile {processing_profile!r}; expected one of "
            "sanitized_media, structured_only, task_minimal, local_only"
        ) from exc
    tightened = _tightest_processing_profile(config.effective_processing_profile, requested)
    return _clamp_non_media_profile_flags(
        config.model_copy(update={"enabled": True, "processing_profile": tightened})
    )


def build_org_policy_fields() -> dict[str, Any]:
    """Return the path-free organization lock fields for policy payloads."""
    policy, status = load_active_org_policy_with_status()
    locked = bool(status.locked or status.locked_failure)
    locked_attenuation = (
        policy.watermark_attenuation if policy is not None else None
    )
    return {
        "org_policy_locked": locked,
        "org_policy_locked_failure": bool(status.locked_failure),
        "org_policy_source": status.source.value,
        "org_policy_sha256": status.sha256,
        "org_policy_fingerprint": status.policy_fingerprint,
        "org_locked_watermark_attenuation": locked_attenuation,
        "org_locked_processing_profile": (
            policy.effective_processing_profile.value if policy is not None else None
        ),
        "identity_trust_tier": resolve_identity_trust_tier(status).value,
        "identity_trust_note": IDENTITY_TRUST_NOTE,
        "storage_erasure_note": STORAGE_ERASURE_DISCLAIMER,
    }


def build_proxy_summary(proxy: Any) -> dict[str, Any]:
    """Summarize the proxy topology without exposing any credential or path."""
    mode = getattr(proxy, "mode", "direct_only")
    hosts = getattr(proxy, "allowed_proxy_hosts", ()) or ()
    return {
        "mode": mode,
        "require_tls_proxy": bool(getattr(proxy, "require_tls_proxy", True)),
        "allow_loopback_http_proxy": bool(
            getattr(proxy, "allow_loopback_http_proxy", False)
        ),
        "allowed_proxy_hosts": [str(host) for host in hosts],
        "has_ca_bundle": bool(getattr(proxy, "ca_bundle_path", None)),
    }


def get_active_studio_job_ids(owner: Any) -> set[str]:
    """Read the job manager's active set without importing or changing it."""
    manager = getattr(owner, "_job_manager", None)
    if manager is None:
        return set()
    try:
        active = getattr(manager, "active_job_ids", None)
        if callable(active):
            active = active()
        if active is None:
            active = getattr(manager, "_running_job_ids", ())
        if active is None:
            return set()
        return {str(item) for item in active if str(item)}
    except Exception:
        return set()


def _job_dir(work_root: Path | str, job_id: str) -> Path:
    clean = _validate_studio_job_id(str(job_id))
    root = Path(work_root).resolve()
    target = (root / clean).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("invalid job id")
    if not target.is_dir():
        raise FileNotFoundError(f"job working directory not found: {clean}")
    return target


def _normalize_zone(zone: str) -> str:
    requested = str(zone or "all").strip().lower()
    if requested not in {"z0", "z1", "all"}:
        raise ValueError(f"unknown retention zone: {zone!r}")
    return requested


def export_job_privacy_audit_payload(
    work_root: Path | str, job_id: str, *, fmt: str = "json"
) -> dict[str, Any]:
    """Build a body-free JSON/Markdown audit export for one job."""
    key = str(fmt or "json").strip().lower()
    if key not in _AUDIT_FORMATS:
        raise ValueError(f"unsupported audit export format {fmt!r}")
    export_format, content_type, suffix = _AUDIT_FORMATS[key]
    job_dir = _job_dir(work_root, job_id)
    clean = job_dir.name
    _, status = load_active_org_policy_with_status()
    summary, rendered = export_job_audit_summary(
        JobStore(job_dir), clean, format=export_format, org_policy_status=status
    )
    return {
        "job_id": clean,
        "format": export_format,
        "content_type": content_type,
        "filename": f"{clean}-privacy-audit{suffix}",
        "content": rendered,
        "summary": summary,
    }


def cleanup_job_privacy_payload(
    work_root: Path | str,
    job_id: str,
    *,
    zone: str = "all",
    dry_run: bool = False,
    force: bool = False,
    active_job_ids: Iterable[str] = (),
    privacy_config: PrivacyConfig | None = None,
) -> dict[str, Any]:
    """Plan or run Z0/Z1 cleanup for one job directory."""
    requested = _normalize_zone(zone)
    job_dir = _job_dir(work_root, job_id)
    active = {str(item) for item in active_job_ids}
    report = run_job_retention_cleanup(
        job_dir,
        zone=requested,
        dry_run=dry_run,
        force=force,
        active=job_dir.name in active,
        effective_privacy=privacy_config,
    )
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return payload


def cleanup_work_root_privacy_payload(
    work_root: Path | str,
    *,
    zone: str = "all",
    dry_run: bool = False,
    force: bool = False,
    active_job_ids: Iterable[str] = (),
    privacy_config: PrivacyConfig | None = None,
) -> dict[str, Any]:
    """Plan or run retention cleanup across a whole work root."""
    requested = _normalize_zone(zone)
    root = Path(work_root)
    if not root.is_dir():
        raise FileNotFoundError(f"work root not found: {root}")
    report = run_work_root_retention_cleanup(
        root,
        zone=requested,
        dry_run=dry_run,
        force=force,
        active_job_ids=tuple(str(item) for item in active_job_ids),
        effective_privacy=privacy_config,
    )
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    return payload


__all__ = [
    "FORBIDDEN_POLICY_OVERRIDE_KEYS",
    "SAFE_POLICY_OVERRIDE_KEYS",
    "build_org_policy_fields",
    "build_proxy_summary",
    "cleanup_job_privacy_payload",
    "cleanup_work_root_privacy_payload",
    "export_job_privacy_audit_payload",
    "extract_privacy_submission_options",
    "get_active_studio_job_ids",
    "sanitize_http_privacy_overrides",
    "tighten_processing_profile",
]
