"""Config, VLM diagnostics, and endpoint-probe routes for Web Studio."""

from __future__ import annotations

import dataclasses
import inspect
import os
import sys
import tempfile
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol

from video_scribe import __version__
from video_scribe.config import (
    PROVIDER_NAMES,
    PROVIDER_PRESETS,
    AppConfig,
    PrivacyConfig,
    _fail_closed_privacy_config,
    tighten_with_org_policy,
)
from video_scribe.export.pdf import pdf_engine_available
from video_scribe.presets import PRESETS_BY_ID, STUDIO_PRESETS, resolve_provider_or_preset
from video_scribe.privacy import PrivacyGateway, PrivacyPolicyEngine
from video_scribe.privacy.governance import load_active_org_policy_with_status
from video_scribe.recognition.openai_vlm import (
    check_vlm_endpoint,
    is_local_endpoint,
    recognition_is_configured,
)
from video_scribe.schemas.privacy import PrivacyMode
from video_scribe.state.store import JobStore
from video_scribe.web.http_security import SecureLoopbackRequestHandler
from video_scribe.web.job_manager import StudioJobManager
from video_scribe.web.job_models import (
    MAX_FILES_PER_UPLOAD,
    MAX_TOTAL_UPLOADS,
    MAX_UPLOAD_BYTES,
    _collect_known_secrets,
    _redact_text,
    apply_recognition_overrides,
)
from video_scribe.web.settings_store import (
    SettingsValidationError,
    StudioSettingsStore,
    diagnose_vlm_connection,
)


class ConfigRouteOwner(Protocol):
    """Subset of ``WebStudioServer`` used by config/VLM route handlers."""

    def _config_payload(self) -> dict[str, Any]: ...
    def _update_vlm_config(self, body: dict[str, Any]) -> dict[str, Any]: ...
    def _test_vlm_v3(self, body: dict[str, Any]) -> dict[str, Any]: ...
    def _check_vlm_payload(self, body: dict[str, Any]) -> dict[str, Any]: ...


def load_initial_studio_state(
    base_config: AppConfig,
    work_root: Path | str,
    output_root: Path | str,
    config_dir: Path | str | None,
) -> tuple[StudioSettingsStore, AppConfig, Path, Path]:
    """Initialize ``StudioSettingsStore`` and apply persisted roots/VLM defaults."""
    resolved_work = Path(work_root)
    resolved_out = Path(output_root)
    settings_store = StudioSettingsStore(
        config_dir=Path(config_dir) if config_dir is not None else None,
        work_root=resolved_work,
    )
    updated_config = base_config
    if settings_store.settings_path.is_file() or settings_store.env_path.is_file():
        saved_work, saved_out = settings_store.load_storage_roots()
        if saved_work is not None:
            resolved_work = saved_work
        if saved_out is not None:
            resolved_out = saved_out
        updated_config = base_config.model_copy(
            update={
                "recognition": settings_store.apply_to_recognition_config(
                    base_config.recognition
                )
            }
        )
    return settings_store, updated_config, resolved_work, resolved_out


_CONTAINER_ENV_VALUES = frozenset({"1", "true", "yes"})


def can_open_local_folder(*, has_custom_opener: bool = False) -> bool:
    """Return whether the host can reveal a folder in a desktop file manager."""
    if has_custom_opener:
        return True
    if Path("/.dockerenv").exists():
        return False
    container_flag = os.environ.get("VIDEO_SCRIBE_CONTAINER", "")
    if container_flag.strip().lower() in _CONTAINER_ENV_VALUES:
        return False
    if sys.platform.startswith("linux"):
        has_display = bool(os.environ.get("DISPLAY", "").strip())
        has_wayland = bool(os.environ.get("WAYLAND_DISPLAY", "").strip())
        if not has_display and not has_wayland:
            return False
    return True


def build_config_payload(
    config: AppConfig,
    settings_store: StudioSettingsStore,
    job_manager: StudioJobManager,
    *,
    lang: str,
    work_root: Path,
    output_root: Path,
    has_custom_opener: bool = False,
) -> dict[str, Any]:
    """Build the ``GET /api/config`` payload."""
    rec = config.recognition
    vlm_info = settings_store.get_vlm_dict(config)
    has_api_key = bool(vlm_info.get("has_key"))
    providers_payload = [
        {
            "name": name,
            "base_url": PROVIDER_PRESETS[name]["base_url"],
            "model": PROVIDER_PRESETS[name]["model"],
            "is_local": is_local_endpoint(str(PROVIDER_PRESETS[name]["base_url"])),
        }
        for name in PROVIDER_NAMES
    ]
    pdf_ok, pdf_reason = pdf_engine_available()
    pdf_cap: dict[str, Any] = {"ok": pdf_ok}
    if not pdf_ok and pdf_reason:
        pdf_cap["reason_key"] = pdf_reason

    return {
        "version": __version__,
        "lang": lang,
        "work_root": str(work_root),
        "output_root": str(output_root),
        "defaults": {
            "provider": rec.provider,
            "base_url": rec.base_url,
            "model": rec.model,
            "has_api_key": has_api_key,
            "mode": "auto",
            "motion_mode": "auto",
            "formats": [fmt.value for fmt in config.export.formats],
            "enhance": config.ingest.photo_enhance,
            "dewarp": config.ingest.photo_dewarp,
            "dedup_burst": config.ingest.photo_dedup_burst,
            "generate_report": True,
        },
        "providers": providers_payload,
        "limits": {
            "max_upload_bytes": MAX_UPLOAD_BYTES,
            "max_files_per_upload": MAX_FILES_PER_UPLOAD,
            "max_total_uploads": MAX_TOTAL_UPLOADS,
        },
        "recent_jobs": job_manager.list_jobs()[:30],
        "vlm": vlm_info,
        "presets": list(STUDIO_PRESETS),
        "storage": {
            "work_root": str(work_root),
            "output_root": str(output_root),
            "config_path": settings_store.config_path_hint,
        },
        "capabilities": {
            "formats": {
                "md": {"ok": True},
                "docx": {"ok": True},
                "pdf": pdf_cap,
                "obsidian": {"ok": True},
                "notion": {"ok": True},
                "json": {"ok": True},
            },
            "can_open_folder": bool(
                can_open_local_folder(has_custom_opener=has_custom_opener)
            ),
            "dual_lane_queue": True,
            "cooperative_cancel": True,
        },
        "batch_size": rec.batch_size_page,
    }


def update_vlm_config(
    body: dict[str, Any],
    *,
    current_config: AppConfig,
    settings_store: StudioSettingsStore,
    job_manager: StudioJobManager,
) -> tuple[AppConfig, dict[str, Any]]:
    """Persist updated Studio VLM settings and refresh ``AppConfig``."""
    vlm_in = body.get("vlm") if isinstance(body.get("vlm"), dict) else body
    if not isinstance(vlm_in, dict):
        raise SettingsValidationError("invalid_preset", "Invalid config payload")
    preset = str(vlm_in.get("preset") or "").strip()
    group = (
        str(vlm_in["group"]).strip()
        if isinstance(vlm_in.get("group"), str) and vlm_in["group"].strip()
        else None
    )
    base_url = str(vlm_in["base_url"]) if isinstance(vlm_in.get("base_url"), str) else None
    model = str(vlm_in.get("model") or "")
    api_key = str(vlm_in["api_key"]) if isinstance(vlm_in.get("api_key"), str) else None
    clear_key = bool(vlm_in.get("clear_key", False))

    vlm_dict = settings_store.save_vlm(
        group=group,
        preset=preset,
        base_url=base_url,
        model=model,
        api_key=api_key,
        clear_key=clear_key,
        base_config=current_config,
    )
    new_rec = settings_store.apply_to_recognition_config(current_config.recognition)
    updated_config = current_config.model_copy(update={"recognition": new_rec})
    job_manager.update_base_config(updated_config)
    return updated_config, {
        "ok": True,
        "vlm": vlm_dict,
        "applies": "next_job" if job_manager.has_active_jobs() else "immediate",
    }


def _active_privacy_config(config: AppConfig) -> PrivacyConfig | None:
    """Return the privacy policy when it must gate outbound diagnostics.

    The organization policy is re-read on every probe so a lock installed while
    the long-running Studio process is up still forces the Privacy Gateway.
    """
    locked_policy, status = load_active_org_policy_with_status()
    if status.locked_failure:
        return _fail_closed_privacy_config()
    if status.locked:
        effective = PrivacyConfig.strict_default()
        if locked_policy is not None:
            effective = tighten_with_org_policy(effective, locked_policy)
        return effective.model_copy(update={"enabled": True})
    privacy = config.privacy
    if privacy.enabled or privacy.mode == PrivacyMode.OFFLINE:
        return privacy
    return None


def _accepts_kwarg(func: Callable[..., Any], name: str) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _accepts_privacy_kwarg(func: Callable[..., Any]) -> bool:
    return _accepts_kwarg(func, "privacy_config")


def _scoped_privacy_gateway(privacy: PrivacyConfig) -> PrivacyGateway:
    """Build an ephemeral probe gateway; the policy still governs every request."""
    probe_root = Path(tempfile.mkdtemp(prefix="vs-privacy-probe-"))
    return PrivacyGateway(
        store=JobStore(probe_root),
        config=privacy,
        policy_engine=PrivacyPolicyEngine(privacy),
    )


def test_vlm_v3(
    body: dict[str, Any],
    *,
    current_config: AppConfig,
    settings_store: StudioSettingsStore,
) -> dict[str, Any]:
    """Run Studio v3 VLM connection diagnostics and persist last test fingerprint."""
    current = settings_store.get_vlm_dict(current_config)
    preset = str(body.get("preset") or current["preset"]).strip().lower()
    if preset not in PRESETS_BY_ID:
        raise SettingsValidationError("invalid_preset", f"Unknown preset: {preset!r}")
    preset_meta = PRESETS_BY_ID[preset]
    group = str(body.get("group") or preset_meta["group"]).strip().lower()
    base_url = str(
        body.get("base_url")
        if isinstance(body.get("base_url"), str) and body["base_url"].strip()
        else (current["base_url"] if preset == current["preset"] else preset_meta["base_url"])
    ).strip()
    models_list = preset_meta["models"]
    default_model = (
        current["model"]
        if preset == current["preset"]
        else (models_list[0] if models_list else current_config.recognition.model)
    )
    model = str(
        body.get("model")
        if isinstance(body.get("model"), str) and body["model"].strip()
        else default_model
    ).strip()
    raw_api_key = body.get("api_key") if isinstance(body.get("api_key"), str) else None
    probe = str(body.get("probe") or "vision").strip().lower()
    if probe not in {"ping", "vision"}:
        probe = "vision"

    fp, eff_key, _has_key = settings_store.draft_fingerprint(
        group=group,
        preset=preset,
        base_url=base_url,
        model=model,
        api_key=raw_api_key,
        base_config=current_config,
    )
    secrets_list = _collect_known_secrets(
        current_config.recognition.api_key, eff_key, raw_api_key or ""
    )
    diag = diagnose_vlm_connection(
        group=group,
        preset=preset,
        base_url=base_url,
        model=model,
        api_key=eff_key,
        probe=probe,
        timeout_sec=15.0,
        known_secrets=secrets_list,
        fingerprint=fp,
        privacy_config=_active_privacy_config(current_config),
    )
    settings_store.record_last_test(diag)
    return diag


def check_vlm_payload(
    body: dict[str, Any],
    *,
    current_config: AppConfig,
    check_vlm_fn: Callable[..., Any] = check_vlm_endpoint,
    privacy_config: PrivacyConfig | None = None,
) -> dict[str, Any]:
    """Validate overrides and probe a VLM endpoint via ``check_vlm_fn``."""
    rec = current_config.recognition
    req_provider = (
        str(body["provider"]).strip().lower()
        if isinstance(body.get("provider"), str) and body["provider"].strip()
        else rec.provider
    )
    try:
        resolve_provider_or_preset(req_provider)
    except ValueError as exc:
        raise ValueError(f"Invalid provider {req_provider!r}") from exc

    req_base_url = (
        str(body["base_url"]).strip()
        if isinstance(body.get("base_url"), str) and body["base_url"].strip()
        else None
    )
    req_model = (
        str(body["model"]).strip()
        if isinstance(body.get("model"), str) and body["model"].strip()
        else None
    )
    req_api_key = (
        str(body["api_key"]).strip()
        if isinstance(body.get("api_key"), str) and body["api_key"].strip()
        else None
    )
    timeout_sec = max(1.0, min(60.0, float(body.get("timeout_sec") or 10.0)))

    effective = apply_recognition_overrides(
        rec,
        provider=req_provider,
        base_url=req_base_url,
        model=req_model,
        api_key=req_api_key,
        apply_env_fallback=True,
    )
    secrets_list = _collect_known_secrets(rec.api_key, effective.api_key, req_api_key or "")
    privacy = (
        privacy_config if privacy_config is not None else _active_privacy_config(current_config)
    )
    if privacy is not None:
        if _accepts_privacy_kwarg(check_vlm_fn):
            kwargs: dict[str, Any] = {"privacy_config": privacy}
            if _accepts_kwarg(check_vlm_fn, "privacy_gateway"):
                kwargs["privacy_gateway"] = _scoped_privacy_gateway(privacy)
            result = check_vlm_fn(effective, timeout_sec=timeout_sec, **kwargs)
        else:
            diag = diagnose_vlm_connection(
                group="local" if is_local_endpoint(effective.base_url) else "cloud",
                preset="custom",
                base_url=effective.base_url,
                model=effective.model,
                api_key=effective.api_key,
                probe="vision",
                timeout_sec=timeout_sec,
                known_secrets=secrets_list,
                privacy_config=privacy,
            )
            payload = dict(diag)
            payload.update(
                {
                    "provider": effective.provider,
                    "base_url": effective.base_url,
                    "model": effective.model,
                    "configured": bool(
                        recognition_is_configured(effective) and diag.get("ok")
                    ),
                    "reachable": bool(diag.get("ok")),
                }
            )
            return payload
    else:
        result = check_vlm_fn(effective, timeout_sec=timeout_sec)
    payload = dataclasses.asdict(result)
    payload["ok"] = bool(result.configured and result.reachable and result.model_found is not False)
    payload["configured"] = bool(recognition_is_configured(effective) and result.configured)
    if payload.get("error"):
        payload["error"] = _redact_text(str(payload["error"]), secrets_list)
    if payload.get("hint"):
        payload["hint"] = _redact_text(str(payload["hint"]), secrets_list)
    return payload


def handle_config_get(
    handler: SecureLoopbackRequestHandler,
    owner: ConfigRouteOwner,
    raw_path: str,
    *,
    head_only: bool,
) -> bool:
    """Handle GET/HEAD requests for ``/api/config`` and ``/api/check-vlm``."""
    if raw_path == "/api/config":
        handler.send_json(HTTPStatus.OK, owner._config_payload(), head_only=head_only)
        return True
    if raw_path == "/api/check-vlm":
        handler.send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": "method_not_allowed"},
            head_only=head_only,
            close=True,
        )
        return True
    return False


def handle_config_post(
    handler: SecureLoopbackRequestHandler,
    owner: ConfigRouteOwner,
    raw_path: str,
) -> bool:
    """Handle POST requests for ``/api/check-vlm`` and ``/api/config/test-vlm``."""
    if raw_path == "/api/check-vlm":
        body = handler.read_json_body(allow_empty=True)
        if body is None:
            return True
        try:
            result = owner._check_vlm_payload(body)
        except ValueError as exc:
            handler.send_json(
                HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "detail": str(exc)}
            )
            return True
        handler.send_json(HTTPStatus.OK, result)
        return True

    if raw_path == "/api/config/test-vlm":
        body = handler.read_json_body(allow_empty=True)
        if body is None:
            return True
        try:
            result = owner._test_vlm_v3(body)
        except SettingsValidationError as exc:
            handler.send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "code": exc.code, "message_key": exc.message_key},
            )
            return True
        handler.send_json(HTTPStatus.OK, result)
        return True

    return False


def handle_config_put(
    handler: SecureLoopbackRequestHandler,
    owner: ConfigRouteOwner,
    expected_token: str,
    raw_path: str,
) -> bool:
    """Handle ``PUT /api/config``."""
    if raw_path != "/api/config":
        return False
    if not handler.check_token(expected_token, include_csrf_code=True, close_on_fail=True):
        return True
    body = handler.read_json_body(allow_empty=False)
    if body is None:
        return True
    try:
        result = owner._update_vlm_config(body)
    except SettingsValidationError as exc:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {
                "ok": False,
                "code": exc.code,
                "message_key": exc.message_key,
                "detail_safe": str(exc),
            },
        )
        return True
    handler.send_json(HTTPStatus.OK, result)
    return True
