"""Loopback REST routes for the Web Studio Privacy Center."""

from __future__ import annotations

import re
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote

from video_scribe.config import PrivacyConfig
from video_scribe.privacy import PrivacyError
from video_scribe.web.http_security import SecureLoopbackRequestHandler
from video_scribe.web.job_models import MAX_JSON_BODY_BYTES
from video_scribe.web.privacy_governance_views import (
    cleanup_job_privacy_payload,
    cleanup_work_root_privacy_payload,
    export_job_privacy_audit_payload,
    get_active_studio_job_ids,
)
from video_scribe.web.privacy_views import (
    approve_job_privacy,
    get_effective_privacy_policy_payload,
    get_job_privacy_payload,
    get_job_privacy_report_payload,
    prepare_job_privacy,
    resolve_privacy_preview_image,
    revoke_job_privacy,
    save_job_privacy_boxes,
)

_PATH_RE = re.compile(
    r"^/api/jobs/(?P<job_id>[^/]+)/privacy(?:/(?P<action>.+))?$", re.IGNORECASE
)


class PrivacyRouteOwner(Protocol):
    @property
    def work_root(self) -> Path: ...

    @property
    def output_root(self) -> Path: ...

    @property
    def _config(self) -> Any: ...

    @property
    def _settings_store(self) -> Any: ...


def _owner_privacy_config(owner: PrivacyRouteOwner) -> PrivacyConfig | None:
    config = getattr(owner, "_config", None)
    privacy = getattr(config, "privacy", None)
    return privacy if isinstance(privacy, PrivacyConfig) else None


def _policy_config_dir(owner: PrivacyRouteOwner) -> Path | None:
    store = getattr(owner, "_settings_store", None)
    config_dir = getattr(store, "config_dir", None)
    return Path(config_dir) if config_dir is not None else None


def _split_action(action: str | None) -> tuple[str | None, str | None]:
    if not action:
        return None, None
    parts = [unquote(part) for part in action.split("/") if part]
    if not parts:
        return None, None
    if parts[0] == "preview" and len(parts) >= 2:
        return "preview", parts[1]
    return parts[0].lower(), None


def _error_payload(exc: BaseException) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "error": type(exc).__name__,
        "detail_safe": str(exc),
    }
    if isinstance(exc, PrivacyError):
        if exc.decision is not None:
            payload["decision"] = exc.decision.value
        payload["reason_codes"] = [code.value for code in exc.reason_codes]
    return payload


def _send_error(
    handler: SecureLoopbackRequestHandler,
    exc: BaseException,
    *,
    head_only: bool = False,
) -> None:
    status = (
        HTTPStatus.NOT_FOUND
        if isinstance(exc, FileNotFoundError)
        else HTTPStatus.BAD_REQUEST
    )
    handler.send_json(status, _error_payload(exc), head_only=head_only)


def handle_privacy_get(
    handler: SecureLoopbackRequestHandler,
    owner: PrivacyRouteOwner,
    raw_path: str,
    query_params: dict[str, list[str]],
    *,
    head_only: bool,
) -> bool:
    """Handle GET/HEAD requests under ``/api/privacy`` and ``/api/jobs/*/privacy``."""
    if raw_path == "/api/privacy/policy":
        handler.send_json(
            HTTPStatus.OK,
            get_effective_privacy_policy_payload(_policy_config_dir(owner)),
            head_only=head_only,
        )
        return True
    match = _PATH_RE.match(raw_path)
    if match is None:
        return False
    job_id = unquote(match.group("job_id"))
    action, frame_id = _split_action(match.group("action"))
    try:
        if action is None:
            handler.send_json(
                HTTPStatus.OK,
                get_job_privacy_payload(owner.work_root, job_id),
                head_only=head_only,
            )
            return True
        if action == "report":
            handler.send_json(
                HTTPStatus.OK,
                get_job_privacy_report_payload(owner.work_root, job_id),
                head_only=head_only,
            )
            return True
        if action == "audit-export":
            formats = query_params.get("format") or ["json"]
            export = export_job_privacy_audit_payload(
                owner.work_root, job_id, fmt=formats[0]
            )
            handler.send_bytes(
                HTTPStatus.OK,
                str(export["content"]).encode("utf-8"),
                content_type=str(export["content_type"]),
                head_only=head_only,
                cache_control="no-store",
                extra_headers={
                    "Content-Disposition": (
                        f'attachment; filename="{export["filename"]}"'
                    )
                },
            )
            return True
        if action == "preview" and frame_id:
            zones = query_params.get("zone") or ["z1"]
            status, path, mime = resolve_privacy_preview_image(
                owner.work_root, job_id, frame_id, zone=zones[0]
            )
            if status != "ok" or path is None:
                handler.send_json(
                    HTTPStatus.NOT_FOUND if status == "not_found" else HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": status},
                    head_only=head_only,
                )
                return True
            handler.send_bytes(
                HTTPStatus.OK,
                path.read_bytes(),
                content_type=mime or "application/octet-stream",
                head_only=head_only,
                cache_control="no-store",
            )
            return True
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        _send_error(handler, exc, head_only=head_only)
        return True
    return False


def handle_privacy_post(
    handler: SecureLoopbackRequestHandler,
    owner: PrivacyRouteOwner,
    raw_path: str,
) -> bool:
    """Handle POST requests for prepare, approve, revoke, boxes, and cleanup."""
    if raw_path.rstrip("/") == "/api/privacy/retention/cleanup":
        body = handler.read_json_body(
            allow_empty=True, max_bytes=MAX_JSON_BODY_BYTES
        )
        if body is None:
            return True
        try:
            result = cleanup_work_root_privacy_payload(
                owner.work_root,
                zone=str(body.get("zone") or "all"),
                dry_run=bool(body.get("dry_run")),
                force=bool(body.get("force")),
                active_job_ids=get_active_studio_job_ids(owner),
                privacy_config=_owner_privacy_config(owner),
            )
        except (ValueError, FileNotFoundError, PrivacyError) as exc:
            _send_error(handler, exc)
            return True
        handler.send_json(HTTPStatus.OK, result)
        return True
    match = _PATH_RE.match(raw_path)
    if match is None:
        return False
    job_id = unquote(match.group("job_id"))
    action, _ = _split_action(match.group("action"))
    if action not in {"prepare", "approve", "revoke", "boxes", "cleanup"}:
        return False
    body = handler.read_json_body(allow_empty=True, max_bytes=MAX_JSON_BODY_BYTES)
    if body is None:
        return True
    overrides = body.get("policy_overrides")
    requested_profile = body.get("processing_profile")
    if requested_profile is None and isinstance(overrides, dict):
        requested_profile = overrides.get("processing_profile")
    try:
        if action == "prepare":
            result = prepare_job_privacy(
                owner.work_root,
                job_id,
                policy_overrides=overrides if isinstance(overrides, dict) else None,
                manual_boxes=body.get("manual_boxes")
                if isinstance(body.get("manual_boxes"), list)
                else None,
                source_classification=body.get("source_classification"),
                privacy_config=_owner_privacy_config(owner),
                processing_profile=requested_profile,
            )
        elif action == "boxes":
            boxes = body.get("manual_boxes")
            if not isinstance(boxes, list):
                raise ValueError("manual_boxes must be a list")
            result = save_job_privacy_boxes(
                owner.work_root,
                job_id,
                manual_boxes=boxes,
            )
        elif action == "approve":
            result = approve_job_privacy(
                owner.work_root,
                job_id,
                grantor_role=str(body.get("grantor_role") or ""),
                source_classification=str(body.get("source_classification") or "unknown"),
                allowed_categories=body.get("allowed_categories")
                if isinstance(body.get("allowed_categories"), list)
                else None,
                allowed_purposes=body.get("allowed_purposes")
                if isinstance(body.get("allowed_purposes"), list)
                else None,
                allowed_destination_ids=body.get("allowed_destination_ids")
                if isinstance(body.get("allowed_destination_ids"), list)
                else None,
                ttl_sec=int(body.get("ttl_sec") or 3600),
                privacy_config=_owner_privacy_config(owner),
                processing_profile=requested_profile,
            )
        elif action == "cleanup":
            result = cleanup_job_privacy_payload(
                owner.work_root,
                job_id,
                zone=str(body.get("zone") or "all"),
                dry_run=bool(body.get("dry_run")),
                force=bool(body.get("force")),
                active_job_ids=get_active_studio_job_ids(owner),
                privacy_config=_owner_privacy_config(owner),
            )
        else:
            result = revoke_job_privacy(
                owner.work_root,
                job_id,
                authorization_id=(
                    str(body["authorization_id"])
                    if isinstance(body.get("authorization_id"), str)
                    and body["authorization_id"].strip()
                    else None
                ),
            )
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        _send_error(handler, exc)
        return True
    handler.send_json(HTTPStatus.OK, result)
    return True


__all__ = ["handle_privacy_get", "handle_privacy_post"]
