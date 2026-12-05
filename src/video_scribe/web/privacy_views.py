"""Business logic for the Web Studio Privacy Center.

Everything here is local-only: no function in this module issues network
requests.  Preview images are served from the local Z0 keyframe store or the
sanitized Z1 artifact store with strict containment checks.
"""

from __future__ import annotations

import mimetypes
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from video_scribe.config import (
    PrivacyConfig,
    _clamp_non_media_profile_flags,
    _fail_closed_privacy_config,
    _tightest_processing_profile,
    load_config,
    merge_privacy_configs,
    tighten_with_org_policy,
)
from video_scribe.privacy import (
    ManualRedactionBox,
    PrivacyPolicyEngine,
    build_job_audit_summary,
    resolve_local_ocr_provider,
)
from video_scribe.privacy.engine import FramePrepareInput, PrivacyEngine
from video_scribe.privacy.governance import load_active_org_policy_with_status
from video_scribe.privacy.sanitizer import LocalOcrProvider
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyDecision,
    PrivacyMode,
    ProcessingProfile,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
    derive_payload_profile,
)
from video_scribe.state.store import JobStore
from video_scribe.web.job_models import _validate_studio_job_id
from video_scribe.web.privacy_governance_views import (
    build_org_policy_fields,
    build_proxy_summary,
    sanitize_http_privacy_overrides,
)
from video_scribe.web.privacy_review_helpers import (
    build_frame_entries,
    build_quality_summary,
    coerce_manual_boxes,
    manual_boxes_payload,
    semantic_policy_summary,
    stale_z1,
)
from video_scribe.web.privacy_review_helpers import (
    finding_payload as _finding_payload,
)
from video_scribe.web.privacy_review_helpers import (
    load_approval_rows as _load_approval_rows,
)
from video_scribe.web.privacy_review_helpers import (
    load_authorization_rows as _load_authorization_rows,
)
from video_scribe.web.privacy_review_helpers import (
    load_validation_rows as _load_validation_rows,
)
from video_scribe.web.privacy_review_helpers import (
    parse_enum_list as _parse_enum_list,
)
from video_scribe.web.privacy_review_helpers import (
    validate_destinations_and_purposes as _validate_destinations_and_purposes,
)
from video_scribe.web.privacy_review_helpers import (
    view_payload as _view_payload,
)

PRIVACY_LIMITATION_STATEMENT = (
    "Privacy Shield minimizes risk but cannot guarantee absolute anonymization. "
    "It does not claim that every implicit watermark, steganographic marker, "
    "screen-capture tracing pattern, or unknown visual signal has been removed. "
    "Review sanitized artifacts before sharing them outside this machine."
)

PRIVACY_UNKNOWN_RISK_STATEMENT = (
    "Unknown or unmodelled marks may remain. Detector availability, OCR quality, "
    "and image compression can all hide residual content; treat this report as "
    "evidence of local policy checks, not as proof of anonymity."
)

PRIVACY_H7_BOUNDARY_STATEMENT = (
    "H7 clean-room reconstruction rebuilds a local structured document only from "
    "structured evidence that already passed the privacy gates. It preserves each "
    "block's source classification and provenance, and it never bypasses approval, "
    "validation or org-policy enforcement; reconstructed output is not certified "
    "anonymous."
)

_RESTRICTED_SOURCES = frozenset(
    {
        SourceClassification.UNKNOWN,
        SourceClassification.PROTECTED_THIRD_PARTY,
        SourceClassification.SECRET_BODY,
    }
)

_INVALID_JOB_ID_MESSAGE = "invalid job id"


def _apply_processing_profile(
    policy: PrivacyConfig, processing_profile: str | ProcessingProfile | None
) -> PrivacyConfig:
    """Tighten a policy to the requested profile; never allow a downgrade."""
    if processing_profile is None or processing_profile == "":
        return policy
    try:
        requested = ProcessingProfile(str(processing_profile).strip().lower())
    except ValueError as exc:
        raise ValueError(
            f"invalid processing profile: {processing_profile!r}; expected one of "
            "sanitized_media, structured_only, task_minimal, local_only"
        ) from exc
    tightened = _tightest_processing_profile(
        policy.effective_processing_profile, requested
    )
    updated = policy.model_copy(update={"enabled": True, "processing_profile": tightened})
    locked = load_org_locked_policy()
    if locked is not None:
        updated = tighten_with_org_policy(updated, locked)
    return _clamp_non_media_profile_flags(updated)


def _profile_payload(policy: PrivacyConfig) -> dict[str, Any]:
    return {
        "processing_profile": policy.processing_profile.value,
        "effective_processing_profile": policy.effective_processing_profile.value,
        "effective_payload_profile": policy.effective_payload_profile.value,
        "zero_media_required": policy.effective_processing_profile
        != ProcessingProfile.SANITIZED_MEDIA,
    }


def _now() -> datetime:
    return datetime.now(UTC)


def _resolve_policy(config: PrivacyConfig | None) -> PrivacyConfig:
    if config is not None:
        return config
    try:
        return load_config().privacy
    except Exception:
        return PrivacyConfig.strict_default()


def load_org_locked_policy() -> PrivacyConfig | None:
    """Load the org lock through the single hardened governance entry point."""
    policy, status = load_active_org_policy_with_status()
    if status.locked_failure:
        return _fail_closed_privacy_config()
    return policy


def resolve_effective_privacy_config(
    base: PrivacyConfig | None = None, *, require_enabled: bool = False
) -> PrivacyConfig:
    """Resolve a fail-closed policy with monotonic org-lock tightening."""
    effective = base if base is not None else _resolve_policy(None)
    if not effective.enabled:
        effective = PrivacyConfig.strict_default()
    elif require_enabled:
        effective = effective.model_copy(update={"enabled": True})
    locked = load_org_locked_policy()
    if locked is not None:
        effective = tighten_with_org_policy(effective, locked)
    return effective


def is_private_job_dir(work_dir: Path, job_id: str) -> bool:
    """True when the job carries a privacy record or restricted local artifacts."""
    try:
        job_dir = (Path(work_dir) / job_id).resolve()
        root = Path(work_dir).resolve()
    except (OSError, ValueError):
        return True
    if job_dir == root or not job_dir.is_relative_to(root):
        return True
    if (job_dir / "privacy").is_dir():
        return True
    if not (job_dir / "state.db").is_file():
        return False
    try:
        return JobStore(job_dir).load_privacy_job(job_id) is not None
    except Exception:
        return True


def load_active_job_authorization(
    work_dir: Path, job_id: str
) -> AuthorizationRecord | None:
    """Return the newest active (non-revoked, non-expired) local authorization."""
    job_dir = Path(work_dir)
    if job_dir.name != job_id:
        job_dir = job_dir / job_id
    if not (job_dir / "state.db").is_file():
        return None
    try:
        rows = _load_authorization_rows(JobStore(job_dir), job_id)
    except Exception:
        return None
    now = _now()
    candidates: list[AuthorizationRecord] = []
    for row in rows:
        if row.get("revoked_at_utc"):
            continue
        try:
            record = AuthorizationRecord.model_validate(row)
            expires = datetime.fromisoformat(
                record.expires_at_utc.replace("Z", "+00:00")
            )
        except Exception:
            continue
        if expires.tzinfo is None or expires <= now:
            continue
        candidates.append(record)
    if not candidates:
        return None
    return max(candidates, key=lambda item: item.issued_at_utc)


def build_pipeline_privacy_kwargs(work_dir: Path, job_id: str | None) -> dict[str, Any]:
    """Build pipeline kwargs for an active authorization, if one exists."""
    authorization = load_active_job_authorization(work_dir, job_id) if job_id else None
    return {"privacy_authorization": authorization} if authorization else {}


def is_job_external_shareable(work_dir: Path, job_id: str) -> bool:
    """True only for a sanitized merged-document view approved for external share."""
    try:
        document = JobStore(Path(work_dir) / job_id).load_merged_document()
    except Exception:
        return False
    view = getattr(document, "privacy_view", None) if document is not None else None
    return bool(
        view is not None
        and getattr(view, "view_kind", "") == "sanitized"
        and getattr(view, "shareable_external", False)
    )


def should_hide_job_preview(work_dir: Path, job_id: str) -> bool:
    """True when a private job lacks a sanitized view approved for external share."""
    return is_private_job_dir(work_dir, job_id) and not is_job_external_shareable(
        work_dir, job_id
    )


def scrub_job_views_for_privacy(
    work_dir: Path, payload: dict[str, Any], job_id: str | None = None
) -> dict[str, Any]:
    """Hide source names and plaintext previews for privacy-controlled jobs."""
    resolved_id = job_id or str(payload.get("job_id") or "")
    if not resolved_id or not is_private_job_dir(work_dir, resolved_id):
        return payload
    cleaned = dict(payload)
    for key in ("markdown_preview", "source_name", "source_display", "chapter_title"):
        if key in cleaned:
            cleaned.pop(key, None)
    cleaned["privacy_protected"] = True
    return cleaned


def _work_dir(work_root: Path | str, job_id: str) -> Path:
    try:
        safe_job_id = _validate_studio_job_id(job_id)
    except ValueError as exc:
        raise ValueError(_INVALID_JOB_ID_MESSAGE) from exc
    root = Path(work_root).resolve()
    work_dir = (root / safe_job_id).resolve()
    if work_dir == root or not work_dir.is_relative_to(root):
        raise ValueError(_INVALID_JOB_ID_MESSAGE)
    return work_dir


def _open_store(work_root: Path | str, job_id: str) -> tuple[Path, JobStore]:
    work_dir = _work_dir(work_root, job_id)
    if not work_dir.is_dir():
        raise FileNotFoundError(f"job working directory not found: {job_id}")
    return work_dir, JobStore(work_dir)


def get_effective_privacy_policy_payload(config_dir: Path | str | None) -> dict[str, Any]:
    """Return a sanitized summary of the effective privacy and org policy."""
    try:
        config = load_config(
            studio_config_dir=Path(config_dir) if config_dir is not None else None
        ).privacy
    except Exception:
        config = PrivacyConfig.strict_default()
    destinations = [
        {
            "destination_id": destination.destination_id,
            "trust_class": destination.trust_class.value,
            "scheme": destination.scheme,
            "host": destination.host,
            "port": destination.port,
            "path_prefix": destination.path_prefix,
            "allowed_models": list(destination.allowed_models),
            "allowed_purposes": [
                purpose.value for purpose in destination.allowed_purposes
            ],
            "require_tls": destination.require_tls,
            "vendor_governance": {
                **destination.vendor_governance.model_dump(mode="json"),
                "is_verified": destination.vendor_governance.is_verified,
            },
        }
        for destination in config.approved_destinations
    ]
    org_fields = build_org_policy_fields()
    return {
        "enabled": bool(config.enabled),
        "mode": config.mode.value,
        "processing_profile": config.processing_profile.value,
        "effective_processing_profile": config.effective_processing_profile.value,
        "effective_payload_profile": config.effective_payload_profile.value,
        "zero_media_required": config.effective_processing_profile
        != ProcessingProfile.SANITIZED_MEDIA,
        "default_decision": config.default_decision.value,
        "fail_closed": bool(config.fail_closed),
        "require_authorization": bool(config.require_authorization),
        "require_independent_validation": bool(config.require_independent_validation),
        "allow_original_upload": bool(config.allow_original_upload),
        "allow_raw_audio_upload": bool(config.allow_raw_audio_upload),
        "allow_external_tools": bool(config.allow_external_tools),
        "allow_unapproved_destinations": bool(config.allow_unapproved_destinations),
        **org_fields,
        "watermark_attenuation": config.watermark_attenuation,
        "proxy": build_proxy_summary(config.proxy),
        "checks": config.checks.model_dump(mode="json"),
        "retention": config.retention.model_dump(mode="json"),
        "approved_destinations": destinations,
        "semantic_policy_summary": semantic_policy_summary(config.semantic),
        "limitation_statement": PRIVACY_LIMITATION_STATEMENT,
        "h7_boundary_statement": PRIVACY_H7_BOUNDARY_STATEMENT,
        "limitations": [
            "Sanitization reduces, but does not eliminate, re-identification risk.",
            "Implicit watermarks and unmodelled visual signals may survive cropping.",
            "This policy summary is not a compliance certification.",
        ],
    }


def get_job_privacy_payload(work_root: Path | str, job_id: str) -> dict[str, Any]:
    """Read the local privacy state for one job; never returns plaintext secrets."""
    _, store = _open_store(work_root, job_id)
    store.expire_stale_privacy_approvals(job_id)
    record = store.load_privacy_job(job_id)
    refs = store.list_privacy_artifact_refs(job_id)
    findings = [_finding_payload(f) for f in store.list_privacy_findings(job_id)]
    artifacts = [
        {
            "artifact_id": row.get("artifact_id"),
            "source_id": row.get("source_id"),
            "frame_id": row.get("frame_id"),
            "zone": row.get("zone"),
            "content_type": row.get("content_type"),
            "sha256": row.get("sha256"),
            "size_bytes": row.get("size_bytes"),
            "policy_fingerprint": row.get("policy_fingerprint"),
            "manual_boxes_sha256": row.get("manual_boxes_sha256"),
            "unreadable_regions": row.get("unreadable_regions") or [],
        }
        for row in refs
    ]
    privacy_block = record or {}
    snapshot = privacy_block.get("policy_snapshot") or {}
    profile_value = str(snapshot.get("processing_profile") or "")
    try:
        persisted_profile = ProcessingProfile(profile_value)
    except ValueError:
        persisted_profile = ProcessingProfile.SANITIZED_MEDIA
    try:
        persisted_mode = PrivacyMode(str(privacy_block.get("privacy_mode") or ""))
    except ValueError:
        persisted_mode = PrivacyMode.STANDARD
    effective_profile = (
        ProcessingProfile.LOCAL_ONLY
        if persisted_mode == PrivacyMode.OFFLINE
        else persisted_profile
    )
    keyframes = store.load_keyframes()
    persisted_boxes, computed_sha = store.load_privacy_manual_boxes(job_id)
    boxes_sha = str(privacy_block.get("manual_boxes_sha256") or computed_sha)
    boxes_payload = manual_boxes_payload(persisted_boxes)
    policy_fingerprint = str(privacy_block.get("policy_fingerprint") or "")
    frames = build_frame_entries(
        keyframes,
        refs,
        findings,
        boxes_payload,
        job_id=job_id,
        policy_fingerprint=policy_fingerprint,
        manual_sha=boxes_sha,
    )
    is_stale = bool(
        record is None
        if not keyframes
        else stale_z1(
            keyframes,
            refs,
            policy_fingerprint=policy_fingerprint,
            manual_sha=boxes_sha,
        )
    )
    quality_summary = build_quality_summary(
        keyframes,
        refs,
        findings,
        frames,
        policy_fingerprint=policy_fingerprint,
        manual_sha=boxes_sha,
    )
    return {
        "job_id": job_id,
        "active": record is not None,
        "privacy": record,
        "privacy_mode": privacy_block.get("privacy_mode"),
        "processing_profile": persisted_profile.value,
        "effective_processing_profile": effective_profile.value,
        "effective_payload_profile": derive_payload_profile(
            persisted_mode, persisted_profile
        ).value,
        "zero_media_required": effective_profile
        != ProcessingProfile.SANITIZED_MEDIA,
        "state": privacy_block.get("state"),
        "source_classification": privacy_block.get("source_classification"),
        "policy_fingerprint": policy_fingerprint or None,
        "findings": findings,
        "artifacts": artifacts,
        "frames": frames,
        "manual_boxes": boxes_payload,
        "manual_boxes_sha256": boxes_sha,
        "stale_z1": is_stale,
        "quality_summary": quality_summary,
        "validations": _load_validation_rows(store, job_id),
        "authorizations": _load_authorization_rows(store, job_id),
        "approvals": _load_approval_rows(store, job_id),
        "audit": build_job_audit_summary(store, job_id),
        "view": _view_payload(store),
        "limitation_statement": PRIVACY_LIMITATION_STATEMENT,
    }


def _coerce_manual_boxes(
    manual_boxes: Sequence[ManualRedactionBox | Mapping[str, Any]] | None,
) -> tuple[ManualRedactionBox, ...]:
    """Backwards-compatible wrapper around the hardened validator."""
    return coerce_manual_boxes(manual_boxes)


def save_job_privacy_boxes(
    work_root: Path | str,
    job_id: str,
    *,
    manual_boxes: Sequence[ManualRedactionBox | Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Persist manual boxes and invalidate any stale Z1/authorization state."""
    boxes = _coerce_manual_boxes(manual_boxes)
    _, store = _open_store(work_root, job_id)
    sha, changed = store.save_privacy_manual_boxes(job_id, boxes)
    payload = get_job_privacy_payload(work_root, job_id)
    payload["manual_boxes_sha256"] = sha
    payload["stale_z1"] = True
    payload["boxes_changed"] = changed
    return payload


def prepare_job_privacy(
    work_root: Path | str,
    job_id: str,
    *,
    policy_overrides: Mapping[str, Any] | None = None,
    manual_boxes: Sequence[ManualRedactionBox | Mapping[str, Any]] | None = None,
    source_classification: SourceClassification | str | None = None,
    privacy_config: PrivacyConfig | None = None,
    processing_profile: str | ProcessingProfile | None = None,
    ocr_provider: LocalOcrProvider | None = None,
    local_ocr: Literal["off", "auto", "on"] = "auto",
) -> dict[str, Any]:
    """Build local Z1 candidates for a job.  This function performs zero egress."""
    work_dir, store = _open_store(work_root, job_id)
    sanitized_overrides = (
        sanitize_http_privacy_overrides(policy_overrides) if policy_overrides else {}
    )
    from video_scribe.privacy.policy import resolve_effective_job_privacy_config

    base_policy = (
        resolve_effective_privacy_config(privacy_config, require_enabled=True)
        if privacy_config is not None
        else PrivacyConfig()
    )
    policy = resolve_effective_job_privacy_config(store, job_id, base_policy)
    if not policy.enabled:
        policy = resolve_effective_privacy_config(None, require_enabled=True)
    if sanitized_overrides:
        policy = merge_privacy_configs(
            [policy, PrivacyConfig.model_validate(sanitized_overrides)]
        )
        locked = load_org_locked_policy()
        if locked is not None:
            policy = tighten_with_org_policy(policy, locked)
    policy = _apply_processing_profile(policy, processing_profile)
    classification = (
        SourceClassification(source_classification)
        if source_classification is not None
        else SourceClassification.UNKNOWN
    )
    keyframes = store.load_keyframes()
    if not keyframes:
        raise ValueError("job has no local keyframes to sanitize")
    if manual_boxes is not None:
        boxes = _coerce_manual_boxes(manual_boxes)
        boxes_sha, _boxes_changed = store.save_privacy_manual_boxes(job_id, boxes)
    else:
        loaded_boxes, loaded_sha = store.load_privacy_manual_boxes(job_id)
        boxes = tuple(loaded_boxes)
        boxes_sha = loaded_sha
    frames = []
    for index, record in enumerate(keyframes):
        image_path = Path(record.image_path)
        if not image_path.is_absolute():
            image_path = (work_dir / image_path).resolve()
        frame_id = str(getattr(record, "frame_id", "") or f"frame-{index:04d}")
        frame_boxes = tuple(
            box for box in boxes if box.frame_id is None or box.frame_id == frame_id
        )
        frames.append(
            FramePrepareInput(
                image_path=image_path,
                source=SourceRef(
                    job_id=job_id,
                    source_id=f"frame_{index:04d}",
                    frame_id=frame_id,
                    page_index=index,
                    timestamp_ms=getattr(record, "timestamp_ms", None),
                ),
                manual_boxes=frame_boxes,
            )
        )
    policy_engine = PrivacyPolicyEngine(policy)
    ocr_mode = str(local_ocr).strip().lower()
    if ocr_mode not in {"off", "auto", "on"}:
        raise ValueError(
            f"invalid local OCR mode: {local_ocr!r}; expected 'off', 'auto', or 'on'"
        )
    effective_ocr = resolve_local_ocr_provider(
        ocr_mode,
        explicit_provider=ocr_provider,
        ocr_deep_scan=bool(getattr(policy.checks, "ocr_deep_scan", True)),
    )
    engine = PrivacyEngine(
        policy_engine=policy_engine,
        ocr_provider=effective_ocr,
        require_visual_ocr=(ocr_mode == "on"),
    )
    z1_dir = work_dir / "privacy" / "candidates"
    z1_dir.mkdir(parents=True, exist_ok=True)
    destinations = list(policy.approved_destinations)
    destination_id = destinations[0].destination_id if destinations else ""
    model_id = (
        destinations[0].allowed_models[0]
        if destinations and destinations[0].allowed_models
        else ""
    )
    outcome = engine.prepare_job(
        job_id=job_id,
        frames=frames,
        z1_dir=z1_dir,
        source_classification=classification,
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        destination_id=destination_id,
        model_id=model_id,
    )
    store.upsert_privacy_job(
        job_id,
        privacy_mode=policy.mode,
        state=outcome.state.value,
        source_classification=classification.value,
        policy_fingerprint=outcome.policy_fingerprint,
        policy_snapshot=policy.model_dump(mode="json"),
    )
    store.replace_privacy_findings(job_id, outcome.findings)
    with store.session():
        store.delete_privacy_artifact_refs(job_id, zone="Z1")
        for artifact in outcome.artifacts:
            try:
                rel_path = artifact.output_path.resolve().relative_to(work_dir).as_posix()
            except ValueError:
                rel_path = os.path.relpath(artifact.output_path, work_dir).replace(os.sep, "/")
            store.save_privacy_artifact_ref(
                artifact.artifact_ref,
                job_id=job_id,
                zone="Z1",
                rel_path=rel_path,
                manual_boxes_sha256=boxes_sha,
            )
    if outcome.validation is not None:
        store.save_privacy_validation(outcome.validation, job_id=job_id)
    payload = get_job_privacy_payload(work_root, job_id)
    payload["prepare"] = {
        "decision": outcome.decision.value,
        "state": outcome.state.value,
        "reason_codes": [code.value for code in outcome.reason_codes],
        "artifact_count": len(outcome.artifacts),
        "validation_id": outcome.validation.validation_id
        if outcome.validation is not None
        else None,
        "local_ocr_active": effective_ocr is not None,
        **_profile_payload(policy),
    }
    payload.update(_profile_payload(policy))
    payload["decision"] = outcome.decision.value
    payload["reason_codes"] = [code.value for code in outcome.reason_codes]
    return payload


def approve_job_privacy(
    work_root: Path | str,
    job_id: str,
    *,
    grantor_role: str,
    source_classification: SourceClassification | str,
    allowed_categories: Sequence[MarkCategory | str] | None = None,
    allowed_purposes: Sequence[RequestPurpose | str] | None = None,
    allowed_destination_ids: Sequence[str] | None = None,
    ttl_sec: int = 3600,
    privacy_config: PrivacyConfig | None = None,
    processing_profile: str | ProcessingProfile | None = None,
) -> dict[str, Any]:
    """Server-side validated authorization record; never trusts UI JSON."""
    _, store = _open_store(work_root, job_id)
    record = store.load_privacy_job(job_id)
    if record is None:
        raise ValueError("privacy job has not been prepared locally")
    keyframes = store.load_keyframes()
    refs = store.list_privacy_artifact_refs(job_id)
    _boxes, current_sha = store.load_privacy_manual_boxes(job_id)
    current_fingerprint = str(record.get("policy_fingerprint") or "")
    if not keyframes or stale_z1(
        keyframes,
        refs,
        policy_fingerprint=current_fingerprint,
        manual_sha=current_sha,
    ):
        raise ValueError(
            "sanitized Z1 artifacts are stale; run local prepare before approving"
        )
    from video_scribe.privacy.policy import resolve_effective_job_privacy_config

    base_policy = (
        resolve_effective_privacy_config(privacy_config, require_enabled=True)
        if privacy_config is not None
        else PrivacyConfig()
    )
    policy = resolve_effective_job_privacy_config(store, job_id, base_policy)
    policy = _apply_processing_profile(policy, processing_profile)
    if policy.org_policy_locked_failure:
        raise ValueError("organization privacy policy is locked or unreadable")
    role = str(grantor_role or "").strip().lower()
    if role not in {"owner", "org_admin", "user_confirmed"}:
        raise ValueError(f"invalid grantor role: {grantor_role!r}")
    if load_org_locked_policy() is not None and role in {"owner", "org_admin"}:
        raise ValueError(
            "unauthenticated web clients cannot self-grant owner/org_admin "
            "authorization while an organization lock is active"
        )
    try:
        classification = SourceClassification(source_classification)
    except ValueError as exc:
        raise ValueError(f"invalid source classification: {source_classification!r}") from exc
    categories = _parse_enum_list(allowed_categories, MarkCategory, field="mark category")
    purposes = _parse_enum_list(allowed_purposes, RequestPurpose, field="purpose")
    destination_ids = tuple(dict.fromkeys(str(item) for item in (allowed_destination_ids or ())))
    policy_engine = PrivacyPolicyEngine(policy)
    _validate_destinations_and_purposes(policy_engine, destination_ids, purposes)
    if role == "user_confirmed" and classification in _RESTRICTED_SOURCES:
        raise ValueError(
            "user_confirmed cannot authorize restricted or unknown source classifications"
        )
    if role == "user_confirmed" and not categories:
        raise ValueError("user_confirmed requires explicit non-restricted mark categories")
    if role == "user_confirmed" and any(
        category in {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY} for category in categories
    ):
        raise ValueError("user_confirmed cannot authorize protected or secret-body marks")
    ttl = max(60, min(int(ttl_sec), 7 * 24 * 3600))
    issued = _now()
    authorization = AuthorizationRecord(
        authorization_id=f"auth_{uuid4().hex}",
        job_id=job_id,
        source_classification=classification,
        grantor_role=role,  # type: ignore[arg-type]
        allowed_categories=categories,
        allowed_purposes=purposes,
        allowed_destination_ids=destination_ids,
        issued_at_utc=issued.isoformat(),
        expires_at_utc=(issued + timedelta(seconds=ttl)).isoformat(),
    )
    store.save_privacy_authorization(authorization)
    store.upsert_privacy_job(
        job_id,
        privacy_mode=policy.mode,
        state=str(record.get("state") or "approved"),
        source_classification=classification.value,
        policy_fingerprint=policy_engine.policy_fingerprint,
        policy_snapshot=policy.model_dump(mode="json"),
    )
    store.append_privacy_audit_event(
        job_id=job_id,
        event_type="APPROVE",
        policy_fingerprint=policy_engine.policy_fingerprint,
        decision=PrivacyDecision.ALLOW,
        reason_codes=(),
    )
    payload = get_job_privacy_payload(work_root, job_id)
    payload["authorization"] = authorization.model_dump(mode="json")
    payload["authorization_id"] = authorization.authorization_id
    payload.update(_profile_payload(policy))
    payload["approval_preview"] = {
        "authorization_id": authorization.authorization_id,
        "source_classification": classification.value,
        "grantor_role": role,
        "allowed_categories": [item.value for item in categories],
        "allowed_purposes": [item.value for item in purposes],
        "allowed_destination_ids": list(destination_ids),
        "expires_at_utc": authorization.expires_at_utc,
        **_profile_payload(policy),
    }
    return payload


def revoke_job_privacy(
    work_root: Path | str,
    job_id: str,
    *,
    authorization_id: str | None = None,
) -> dict[str, Any]:
    """Atomically revoke authorizations and pending approvals for a job."""
    _, store = _open_store(work_root, job_id)
    record = store.load_privacy_job(job_id)
    if record is None:
        raise ValueError("privacy job not found")
    revoked_auth, revoked_approvals = store.revoke_privacy_authorizations_and_approvals(
        job_id,
        authorization_id=authorization_id,
        revoked_at_utc=_now().isoformat(),
    )
    policy = _resolve_policy(None)
    store.append_privacy_audit_event(
        job_id=job_id,
        event_type="REVOKE",
        policy_fingerprint=str(
            record.get("policy_fingerprint")
            or PrivacyPolicyEngine(policy).policy_fingerprint
        ),
        decision=PrivacyDecision.BLOCK,
        reason_codes=(ReasonCode.AUTHORIZATION_REVOKED,),
        approval_id=authorization_id,
    )
    payload = get_job_privacy_payload(work_root, job_id)
    payload["revoked"] = {
        "authorizations": revoked_auth,
        "approvals": revoked_approvals,
    }
    payload["revoked_count"] = revoked_auth + revoked_approvals
    return payload


def _frame_matches(store: JobStore, frame_id: str) -> Path | None:
    for record in store.load_keyframes():
        candidate = str(getattr(record, "frame_id", "") or "")
        if candidate == frame_id:
            return Path(record.image_path)
    return None


def resolve_privacy_preview_image(
    work_root: Path | str,
    job_id: str,
    frame_id: str,
    *,
    zone: str = "z1",
) -> tuple[str, Path | None, str | None]:
    """Resolve a Z1 sanitized preview or Z0 local-restricted frame path."""
    work_dir, store = _open_store(work_root, job_id)
    normalized_zone = str(zone or "z1").strip().lower()
    if normalized_zone not in {"z0", "z1"}:
        raise ValueError("zone must be z0 or z1")
    safe_frame_id = str(frame_id or "").strip()
    if not safe_frame_id or "/" in safe_frame_id or "\\" in safe_frame_id or ".." in safe_frame_id:
        raise ValueError("invalid frame id")
    if normalized_zone == "z1":
        forbidden_roots = (
            (work_dir / "keyframes").resolve(),
            (work_dir / "selected_frames").resolve(),
        )
        for row in store.list_privacy_artifact_refs(job_id):
            if str(row.get("zone") or "").upper() != "Z1":
                continue
            if str(row.get("frame_id") or "") != safe_frame_id:
                continue
            rel_path = Path(str(row.get("rel_path") or ""))
            candidate = (work_dir / rel_path).resolve()
            if not candidate.is_relative_to(work_dir) or not candidate.is_file():
                continue
            if any(candidate.is_relative_to(root) for root in forbidden_roots):
                continue
            mime, _ = mimetypes.guess_type(candidate.name)
            return "ok", candidate, mime or "application/octet-stream"
        return "not_found", None, None
    keyframe = _frame_matches(store, safe_frame_id)
    if keyframe is None:
        return "not_found", None, None
    candidate = keyframe if keyframe.is_absolute() else (work_dir / keyframe).resolve()
    candidate = candidate.resolve()
    if not candidate.is_relative_to(work_dir) or not candidate.is_file():
        return "forbidden", None, None
    mime, _ = mimetypes.guess_type(candidate.name)
    return "ok", candidate, mime or "application/octet-stream"


def get_job_privacy_report_payload(
    work_root: Path | str, job_id: str
) -> dict[str, Any]:
    """Return a minimized local privacy review report with no plaintext."""
    payload = get_job_privacy_payload(work_root, job_id)
    audit = payload.get("audit") or {}
    event_counts = audit.get("event_counts") or {}
    egress_events = {
        key: int(event_counts.get(key, 0))
        for key in ("DISPATCH", "COMMITTED", "UNKNOWN_REQUEST_OUTCOME")
    }
    destinations = sorted(
        {
            str(row.get("destination_id"))
            for row in payload.get("approvals") or []
            if row.get("destination_id")
        }
    )
    reason_codes: dict[str, int] = {}
    for finding in payload.get("findings") or []:
        code = str(finding.get("reason") or "")
        if code:
            reason_codes[code] = reason_codes.get(code, 0) + 1
    for validation in payload.get("validations") or []:
        for code in validation.get("reason_codes") or []:
            key = str(code)
            reason_codes[key] = reason_codes.get(key, 0) + 1
    return {
        "job_id": job_id,
        "active": payload.get("active", False),
        "policy_fingerprint": (payload.get("privacy") or {}).get("policy_fingerprint"),
        "privacy_mode": (payload.get("privacy") or {}).get("privacy_mode"),
        "processing_profile": payload.get("processing_profile"),
        "effective_processing_profile": payload.get("effective_processing_profile"),
        "effective_payload_profile": payload.get("effective_payload_profile"),
        "org_locked_processing_profile": build_org_policy_fields()[
            "org_locked_processing_profile"
        ],
        "zero_media_required": bool(payload.get("zero_media_required")),
        "state": (payload.get("privacy") or {}).get("state"),
        "decisions": audit.get("decision_counts") or {},
        "reason_codes": reason_codes,
        "event_counts": event_counts,
        "egress": {"events": egress_events, "total": sum(egress_events.values())},
        "destinations": destinations,
        "findings": payload.get("findings") or [],
        "frames": payload.get("frames") or [],
        "manual_boxes": payload.get("manual_boxes") or [],
        "manual_boxes_sha256": payload.get("manual_boxes_sha256") or "",
        "stale_z1": bool(payload.get("stale_z1")),
        "quality_summary": payload.get("quality_summary") or {},
        "validations": payload.get("validations") or [],
        "view": payload.get("view"),
        "limitation_statement": PRIVACY_LIMITATION_STATEMENT,
        "unknown_risk_statement": PRIVACY_UNKNOWN_RISK_STATEMENT,
    }


def hydrate_job_config_privacy(
    work_root: Path | str, job_id: str | None, job_config: Any
) -> Any:
    """Hydrate persisted job privacy state so Web Studio cannot silently downgrade a privacy job."""
    if not job_id:
        return job_config
    job_dir = Path(work_root) / job_id
    if not job_dir.is_dir():
        return job_config
    from types import SimpleNamespace

    from video_scribe.privacy.policy import resolve_effective_job_privacy_config

    try:
        store_or_stub: Any = (
            JobStore(job_dir)
            if (job_dir / "state.db").is_file()
            else SimpleNamespace(work_dir=job_dir)
        )
        hydrated = resolve_effective_job_privacy_config(
            store_or_stub, job_id, job_config.privacy
        )
    except Exception:
        return job_config
    if hydrated != job_config.privacy:
        return job_config.model_copy(update={"privacy": hydrated})
    return job_config


def sanitize_job_source_name_if_private(work_dir: Path | str, source_name: str) -> str:
    """Return an opaque source label when the job has privacy state."""
    directory = Path(work_dir)
    is_private = (directory / "privacy").is_dir()
    if not is_private:
        state_db = directory / "state.db"
        if state_db.is_file():
            try:
                store = JobStore(directory)
                with store.session() as connection:
                    row = connection.execute(
                        "SELECT 1 FROM privacy_jobs LIMIT 1"
                    ).fetchone()
                is_private = row is not None
            except Exception:
                is_private = False
    if not is_private:
        return source_name
    return "privacy-protected-source"


__all__ = [
    "PRIVACY_H7_BOUNDARY_STATEMENT",
    "PRIVACY_LIMITATION_STATEMENT",
    "PRIVACY_UNKNOWN_RISK_STATEMENT",
    "approve_job_privacy",
    "get_effective_privacy_policy_payload",
    "get_job_privacy_payload",
    "get_job_privacy_report_payload",
    "prepare_job_privacy",
    "resolve_privacy_preview_image",
    "revoke_job_privacy",
    "save_job_privacy_boxes",
    "sanitize_job_source_name_if_private",
]
