"""Job config assembly, lifecycle helpers, and pipeline execution dispatchers."""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import time
from collections import deque
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from video_scribe.cancellation import CancelToken
from video_scribe.config import (
    AppConfig,
    PrivacyConfig,
    RecognitionConfig,
    _fail_closed_privacy_config,
    merge_privacy_configs,
    tighten_with_org_policy,
)
from video_scribe.export.pdf import pdf_engine_available
from video_scribe.ingest.dewarp import DEWARP_MODES
from video_scribe.pipeline import SelectionValidationError, _accepts_keyword, normalize_roi_norm
from video_scribe.privacy.governance import load_active_org_policy_with_status
from video_scribe.recognition.openai_vlm import recognition_is_configured
from video_scribe.revision import RevisionPatch, default_review_path
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.pipeline import JobStatus
from video_scribe.schemas.privacy import PrivacyMode
from video_scribe.schemas.video import MotionMode
from video_scribe.state.store import JobStore
from video_scribe.web.http_security import atomic_write_json, has_unsafe_json_keys, next_tmp_seq
from video_scribe.web.job_models import (
    _CONTROL_CHARS_RE,
    _SUPPORTED_SOURCE_KINDS,
    AINotReadyError,
    JobBusyError,
    RevisionNotFoundError,
    StudioJobRecord,
    UnsupportedRevisionTargetError,
    _collect_known_secrets,
    apply_recognition_overrides,
    parse_common_job_options,
    parse_sort_mode,
    resolve_submission_source,
)
from video_scribe.web.privacy_governance_views import (
    extract_privacy_submission_options,
    sanitize_http_privacy_overrides,
    tighten_processing_profile,
)


def build_job_config(base_config: AppConfig, opts: dict[str, Any]) -> AppConfig:
    """Build per-job ``AppConfig`` applying provider/endpoint/export/enhance overrides."""
    new_rec = apply_recognition_overrides(
        base_config.recognition,
        provider=opts.get("provider"),
        base_url=opts.get("base_url"),
        model=opts.get("model"),
        api_key=opts.get("api_key"),
        apply_env_fallback=False,
    )
    new_export = base_config.export
    if opts.get("formats") is not None:
        new_export = new_export.model_copy(update={"formats": opts["formats"]})
    enhance = opts.get("enhance")
    new_ingest = base_config.ingest
    if enhance is not None:
        new_rec = new_rec.model_copy(update={"photo_enhance": enhance})
        new_ingest = new_ingest.model_copy(update={"photo_enhance": enhance})
        new_export = new_export.model_copy(update={"photo_enhance": enhance})

    new_privacy = base_config.privacy
    privacy_mode = opts.get("privacy_mode")
    privacy_policy = opts.get("privacy_policy")
    processing_profile = opts.get("processing_profile")
    if processing_profile is None and isinstance(privacy_policy, dict):
        processing_profile = privacy_policy.get("processing_profile")
    watermark = opts.get("watermark_attenuation")
    if watermark is not None:
        watermark = str(watermark).strip().lower() or None
    if watermark is not None and watermark not in {"off", "auto", "on"}:
        raise ValueError(f"Invalid watermark attenuation {watermark!r}")
    privacy_requested = bool(
        (isinstance(privacy_mode, str) and privacy_mode.strip())
        or privacy_policy is not None
        or (watermark is not None and watermark != "off")
        or bool(processing_profile)
    )
    if privacy_requested:
        new_privacy = PrivacyConfig.strict_default()
    if isinstance(privacy_mode, str) and privacy_mode.strip():
        try:
            new_privacy = new_privacy.model_copy(
                update={"mode": PrivacyMode(privacy_mode.strip().lower())}
            )
        except ValueError as exc:
            raise ValueError(f"Invalid privacy mode {privacy_mode!r}") from exc
    if privacy_policy is not None:
        if isinstance(privacy_policy, str):
            raise ValueError(
                "Arbitrary filesystem privacy_policy paths are forbidden over HTTP"
            )
        if not isinstance(privacy_policy, dict):
            raise ValueError("privacy_policy must be an inline policy object")
        sanitized = sanitize_http_privacy_overrides(privacy_policy)
        if sanitized:
            inline = PrivacyConfig.model_validate(sanitized).model_copy(
                update={"enabled": True}
            )
            new_privacy = merge_privacy_configs([new_privacy, inline])
    if watermark is not None:
        order = {"off": 0, "auto": 1, "on": 2}
        current = new_privacy.watermark_attenuation
        chosen = watermark if order[watermark] >= order[current] else current
        update: dict[str, Any] = {"watermark_attenuation": chosen}
        if watermark != "off" or new_privacy.enabled:
            update["enabled"] = True
        new_privacy = new_privacy.model_copy(update=update)
    if processing_profile:
        new_privacy = tighten_processing_profile(new_privacy, processing_profile)
    if privacy_requested:
        new_privacy = tighten_with_org_policy(new_privacy, base_config.privacy)
    locked, org_status = load_active_org_policy_with_status()
    if org_status.locked_failure:
        new_privacy = _fail_closed_privacy_config()
    elif org_status.locked:
        if not new_privacy.enabled:
            new_privacy = PrivacyConfig.strict_default()
        if locked is not None:
            new_privacy = tighten_with_org_policy(new_privacy, locked)
        new_privacy = new_privacy.model_copy(update={"enabled": True})

    return base_config.model_copy(
        update={
            "ingest": new_ingest,
            "recognition": new_rec,
            "export": new_export,
            "privacy": new_privacy,
        }
    )


def build_submission_record(
    payload: dict[str, Any],
    *,
    uploads_root: Path,
    base_config: AppConfig,
    default_lang: str,
    max_logs: int,
    strict_ai_check: bool | None,
    has_pipeline_factory: bool,
    resolve_job_dirs_fn: Callable[[str], tuple[Path, Path, Path | None]],
    effective_rec_fn: Callable[[dict[str, Any]], RecognitionConfig],
) -> StudioJobRecord:
    """Validate a ``POST /api/jobs`` payload and build its initial ``StudioJobRecord``."""
    if not isinstance(payload, dict):
        raise ValueError("Job payload must be a JSON object")
    merged_payload = dict(payload)
    if isinstance(payload.get("options"), dict):
        for k, v in payload["options"].items():
            if k not in merged_payload:
                merged_payload[k] = v
    if "mode" not in merged_payload and "motion_mode" in merged_payload:
        merged_payload["mode"] = merged_payload["motion_mode"]

    action = str(merged_payload.get("action") or "direct").strip().lower()
    if action not in {"scan", "direct"}:
        raise ValueError(f"Invalid action {action!r}; use scan or direct")
    raw_source_kind = str(merged_payload.get("source_kind") or "").strip().lower()
    if raw_source_kind and raw_source_kind not in _SUPPORTED_SOURCE_KINDS:
        raise ValueError(f"Invalid source_kind {raw_source_kind!r}")

    raw_sort = (
        merged_payload.get("sort_mode")
        if merged_payload.get("sort_mode") is not None
        else merged_payload.get("sort")
    )
    sort_mode = parse_sort_mode(raw_sort)
    recursive = bool(merged_payload.get("recursive", False))
    source_kind, source_inputs, source_display, batch_opts = resolve_submission_source(
        merged_payload, raw_source_kind, uploads_root, sort_mode, recursive
    )
    if raw_source_kind in {"video", "images"} and source_kind != raw_source_kind:
        raise ValueError(
            f"Requested source_kind={raw_source_kind!r} does not match detected {source_kind!r}"
        )
    if action == "scan" and source_kind == "batch_collection":
        raise ValueError("action='scan' is only supported for video or images sources")

    raw_job_id = merged_payload.get("job_id")
    if raw_job_id is not None and str(raw_job_id).strip():
        work_dir, output_dir, _eff = resolve_job_dirs_fn(str(raw_job_id))
        job_id = work_dir.name
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        job_id = f"studio_{stamp}_{secrets.token_hex(3)}"
        work_dir, output_dir, _eff = resolve_job_dirs_fn(job_id)

    default_mode = "page" if source_kind == "images" else "auto"
    mode_raw = str(merged_payload.get("mode") or default_mode).strip().lower()
    try:
        requested_mode = MotionMode(mode_raw)
    except ValueError as exc:
        raise ValueError(
            f"Invalid mode {mode_raw!r}; use auto, page, or scroll"
        ) from exc

    common_opts = parse_common_job_options(merged_payload, default_lang)
    dedup_burst_val = merged_payload.get("dedup_burst")
    dedup_burst = None if dedup_burst_val is None else bool(dedup_burst_val)
    dewarp_val = merged_payload.get("dewarp")
    dewarp: str | None = None
    if dewarp_val is not None and str(dewarp_val).strip():
        dewarp = str(dewarp_val).strip().lower()
        if dewarp not in DEWARP_MODES:
            raise ValueError(f"Invalid dewarp mode {dewarp!r}")

    if action == "direct":
        should_check_ai = strict_ai_check is True or (
            strict_ai_check is None and (not has_pipeline_factory or "action" in payload)
        )
        if should_check_ai and not recognition_is_configured(effective_rec_fn(common_opts)):
            raise AINotReadyError("cta.need.ai")

    known_secrets = tuple(
        _collect_known_secrets(base_config.recognition.api_key, common_opts["api_key"] or "")
    )
    record = StudioJobRecord(
        job_id=job_id,
        source_kind=source_kind,
        source_display=source_display,
        source_inputs=source_inputs,
        work_dir=work_dir,
        output_dir=output_dir,
        status="queued",
        stage="queued",
        logs=deque(maxlen=max_logs),
        known_secrets=known_secrets,
        options={
            "operation": "extract",
            "action": action,
            "mode": requested_mode,
            "sort_mode": sort_mode,
            "recursive": recursive,
            **batch_opts,
            "generate_report": bool(merged_payload.get("generate_report", True)),
            "dedup_burst": dedup_burst,
            "dewarp": dewarp,
            **extract_privacy_submission_options(merged_payload),
            **common_opts,
        },
    )
    record.append_log(f"Queued {source_kind} job {job_id} ({action}): {source_display}")
    return record


def _run_revise_patch(
    pipeline: Any,
    record: StudioJobRecord,
    job_config: AppConfig,
    default_lang: str,
    set_stage: Callable[[str], None],
) -> None:
    opts = record.options
    patch_path = Path(str(opts["patch_path"]))
    set_stage("revise")
    record.append_log("Applying revision patch and re-exporting")
    try:
        rev_kwargs: dict[str, Any] = {
            "job_id": record.job_id,
            "work_dir": record.work_dir,
            "output_dir": record.output_dir,
            "run_export": True,
            "generate_report": True,
            "report_locale": opts.get("lang", default_lang),
        }
        review_file = default_review_path(record.work_dir)
        if review_file.is_file():
            rev_kwargs["review_path"] = review_file
        if opts.get("formats") is not None:
            rev_kwargs["export_options"] = job_config.export
        if opts.get("enhance") is not None and _accepts_keyword(
            pipeline.apply_revision_patch, "photo_enhance"
        ):
            rev_kwargs["photo_enhance"] = opts["enhance"]
        pipeline.apply_revision_patch(patch_path, **rev_kwargs)
    finally:
        try:
            patch_path.unlink(missing_ok=True)
        except OSError:
            pass


def _run_revise_vlm(
    pipeline: Any,
    record: StudioJobRecord,
    job_config: AppConfig,
    default_lang: str,
    set_stage: Callable[[str], None],
) -> None:
    opts = record.options
    set_stage("revise")
    record.append_log("Running VLM revision and re-exporting")
    vlm_kwargs: dict[str, Any] = {
        "job_id": record.job_id,
        "work_dir": record.work_dir,
        "output_dir": record.output_dir,
        "run_export": True,
        "generate_report": True,
        "report_locale": opts.get("lang", default_lang),
    }
    if opts.get("formats") is not None:
        vlm_kwargs["export_options"] = job_config.export
    if opts.get("enhance") is not None and _accepts_keyword(
        pipeline.revise_with_vlm, "photo_enhance"
    ):
        vlm_kwargs["photo_enhance"] = opts["enhance"]
    pipeline.revise_with_vlm(None, **vlm_kwargs)


def _run_batch_collection(
    pipeline: Any,
    record: StudioJobRecord,
    default_lang: str,
    cancel_token: CancelToken | None,
) -> None:
    opts = record.options
    batch_kwargs: dict[str, Any] = {
        "collection_id": record.job_id,
        "title": opts.get("title"),
        "recursive": opts.get("recursive", False),
        "mode": opts["mode"],
        "sort_mode": opts["sort_mode"],
        "work_dir": record.work_dir,
        "output_dir": record.output_dir,
        "subtitles": opts.get("subtitles", "off"),
        "asr_model": opts.get("asr_model"),
        "include_toc": opts.get("include_toc", True),
        "generate_report": opts.get("generate_report", True),
        "report_locale": opts.get("lang", default_lang),
        "continue_on_error": opts.get("continue_on_error", False),
    }
    for key, opt_key in (
        ("photo_enhance", "enhance"),
        ("dedup_burst", "dedup_burst"),
        ("dewarp", "dewarp"),
    ):
        if opts.get(opt_key) is not None and _accepts_keyword(
            pipeline.batch_extract, key
        ):
            batch_kwargs[key] = opts[opt_key]
    if cancel_token is not None and _accepts_keyword(
        pipeline.batch_extract, "cancel_token"
    ):
        batch_kwargs["cancel_token"] = cancel_token
    pipeline.batch_extract(record.source_inputs[0], **batch_kwargs)


def _run_extract_from_scan(
    pipeline: Any,
    record: StudioJobRecord,
    job_config: AppConfig,
    default_lang: str,
    set_stage: Callable[[str], None],
    cancel_token: CancelToken | None,
) -> None:
    opts = record.options
    set_stage("recognize")
    record.append_log("Extracting selected frames")
    efs_kwargs: dict[str, Any] = {
        "work_dir": record.work_dir,
        "keep_frame_ids": opts["keep_frame_ids"],
        "roi_norm": opts.get("roi_norm"),
        "output_dir": record.output_dir,
        "export_options": job_config.export,
        "isolate_format_errors": True,
        "generate_report": opts.get("generate_report", True),
        "report_lang": opts.get("lang", default_lang),
    }
    if cancel_token is not None and _accepts_keyword(
        pipeline.extract_from_scan, "cancel_token"
    ):
        efs_kwargs["cancel_token"] = cancel_token
    if opts.get("enhance") is not None and _accepts_keyword(
        pipeline.extract_from_scan, "photo_enhance"
    ):
        efs_kwargs["photo_enhance"] = opts["enhance"]
    pipeline.extract_from_scan(record.job_id, **efs_kwargs)


def _run_scan_only(
    pipeline: Any,
    record: StudioJobRecord,
    set_stage: Callable[[str], None],
    mark_awaiting_pick: Callable[[], None],
    cancel_token: CancelToken | None,
) -> None:
    opts = record.options
    set_stage("scan")
    record.append_log("Running zero-cost keyframe scan")
    if record.source_kind == "video":
        scan_kwargs: dict[str, Any] = {
            "job_id": record.job_id,
            "mode": opts["mode"],
            "work_dir": record.work_dir,
        }
        if cancel_token is not None and _accepts_keyword(pipeline.scan, "cancel_token"):
            scan_kwargs["cancel_token"] = cancel_token
        if _accepts_keyword(pipeline.scan, "final_status"):
            scan_kwargs["final_status"] = JobStatus.AWAITING_PICK
        pipeline.scan(record.source_inputs[0], **scan_kwargs)
    else:
        scan_img_kwargs: dict[str, Any] = {
            "job_id": record.job_id,
            "mode": opts["mode"],
            "sort_mode": opts["sort_mode"],
            "recursive": opts["recursive"],
            "work_dir": record.work_dir,
        }
        if cancel_token is not None and _accepts_keyword(
            pipeline.scan_images, "cancel_token"
        ):
            scan_img_kwargs["cancel_token"] = cancel_token
        for key in ("dedup_burst", "dewarp"):
            if opts.get(key) is not None and _accepts_keyword(pipeline.scan_images, key):
                scan_img_kwargs[key] = opts[key]
        if _accepts_keyword(pipeline.scan_images, "final_status"):
            scan_img_kwargs["final_status"] = JobStatus.AWAITING_PICK
        pipeline.scan_images(record.source_inputs, **scan_img_kwargs)

    # Ensure persisted manifest reflects awaiting_pick even for custom factories.
    if (record.work_dir / "state.db").is_file():
        store = JobStore(record.work_dir)
        manifest = store.load_manifest()
        if manifest is not None and manifest.status != JobStatus.AWAITING_PICK:
            store.update_manifest(status=JobStatus.AWAITING_PICK)
    mark_awaiting_pick()
    record.append_log(f"Scan ready for frame picking: {record.job_id}")


def _run_direct_extract(
    pipeline: Any,
    record: StudioJobRecord,
    default_lang: str,
    set_stage: Callable[[str], None],
    cancel_token: CancelToken | None,
) -> None:
    opts = record.options
    if record.source_kind == "video":
        extract_kwargs: dict[str, Any] = {
            "job_id": record.job_id,
            "mode": opts["mode"],
            "work_dir": record.work_dir,
            "output_dir": record.output_dir,
        }
        if cancel_token is not None and _accepts_keyword(
            pipeline.extract, "cancel_token"
        ):
            extract_kwargs["cancel_token"] = cancel_token
        if opts.get("enhance") is not None and _accepts_keyword(
            pipeline.extract, "photo_enhance"
        ):
            extract_kwargs["photo_enhance"] = opts["enhance"]
        pipeline.extract(record.source_inputs[0], **extract_kwargs)
    else:
        img_kwargs: dict[str, Any] = {
            "job_id": record.job_id,
            "mode": opts["mode"],
            "sort_mode": opts["sort_mode"],
            "recursive": opts["recursive"],
            "work_dir": record.work_dir,
            "output_dir": record.output_dir,
        }
        if cancel_token is not None and _accepts_keyword(
            pipeline.extract_images, "cancel_token"
        ):
            img_kwargs["cancel_token"] = cancel_token
        for key, opt_key in (
            ("photo_enhance", "enhance"),
            ("dedup_burst", "dedup_burst"),
            ("dewarp", "dewarp"),
        ):
            if opts.get(opt_key) is not None and _accepts_keyword(
                pipeline.extract_images, key
            ):
                img_kwargs[key] = opts[opt_key]
        pipeline.extract_images(record.source_inputs, **img_kwargs)

    if opts.get("generate_report", True):
        set_stage("report")
        record.append_log("Generating offline inspection report")
        pipeline.generate_report(
            record.job_id,
            work_dir=record.work_dir,
            output_dir=record.output_dir,
            locale=opts.get("lang", default_lang),
        )


def execute_job_operation(
    pipeline: Any,
    record: StudioJobRecord,
    job_config: AppConfig,
    default_lang: str,
    set_stage: Callable[[str], None],
    mark_awaiting_pick: Callable[[], None],
    cancel_token: CancelToken | None = None,
) -> None:
    """Dispatch a single Studio job operation onto ``pipeline``."""
    opts = record.options
    operation = str(opts.get("operation") or "extract")
    record.output_dir.mkdir(parents=True, exist_ok=True)

    if operation == "revise_patch":
        _run_revise_patch(pipeline, record, job_config, default_lang, set_stage)
        return
    if operation == "revise_vlm":
        _run_revise_vlm(pipeline, record, job_config, default_lang, set_stage)
        return
    if record.source_kind == "batch_collection":
        _run_batch_collection(pipeline, record, default_lang, cancel_token)
        return
    if operation == "extract_from_scan":
        _run_extract_from_scan(
            pipeline, record, job_config, default_lang, set_stage, cancel_token
        )
        return
    if operation == "extract" and opts.get("action") == "scan":
        _run_scan_only(pipeline, record, set_stage, mark_awaiting_pick, cancel_token)
        return
    _run_direct_extract(pipeline, record, default_lang, set_stage, cancel_token)


def reconcile_cancelled_manifest(record: StudioJobRecord) -> None:
    """Keep ``state.db`` consistent when a record was cancelled out-of-band."""
    if not (record.work_dir / "state.db").is_file():
        return
    try:
        store = JobStore(record.work_dir)
        manifest = store.load_manifest()
        if manifest is not None and manifest.status != JobStatus.CANCELLED:
            store.update_manifest(status=JobStatus.CANCELLED)
    except Exception as exc:  # pragma: no cover - best-effort consistency
        record.append_log(f"Manifest cancel reconcile failed: {exc}")


def validate_confirm_extract_request(
    payload: dict[str, Any], idempotency_key: str
) -> tuple[tuple[int, dict[str, Any]] | None, str, str, list[str], str]:
    """Validate envelope fields and compute the canonical idempotency hash."""
    if not isinstance(payload, dict):
        return (HTTPStatus.BAD_REQUEST, {"ok": False, "code": "invalid_request"}), "", "", [], ""
    clean_key = (idempotency_key or "").strip()
    if not clean_key or len(clean_key) > 128 or _CONTROL_CHARS_RE.search(clean_key):
        err = (HTTPStatus.BAD_REQUEST, {"ok": False, "code": "invalid_idempotency_key"})
        return err, "", "", [], ""
    basis = str(payload.get("basis") or "keep").strip().lower()
    if basis not in {"keep", "skip"}:
        return (HTTPStatus.BAD_REQUEST, {"ok": False, "code": "invalid_request"}), "", "", [], ""
    raw_frame_ids = payload.get("frame_ids")
    if not isinstance(raw_frame_ids, list) or not all(
        isinstance(fid, str) for fid in raw_frame_ids
    ):
        return (HTTPStatus.BAD_REQUEST, {"ok": False, "code": "invalid_request"}), "", "", [], ""
    req_ids = [fid.strip() for fid in raw_frame_ids if fid.strip()]
    canon = json.dumps(
        {
            "basis": basis,
            "frame_ids": req_ids,
            "roi_norm": payload.get("roi_norm"),
            "formats": payload.get("formats"),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    payload_hash = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    return None, clean_key, basis, req_ids, payload_hash


def validate_confirm_selection_and_formats(
    work_dir: Path,
    basis: str,
    req_ids: list[str],
    raw_roi: Any,
    raw_formats: Any,
    default_formats: Sequence[ExportFormat],
) -> tuple[tuple[int, dict[str, Any]] | None, list[str], list[float], list[ExportFormat]]:
    """Validate selected frames, ROI box, and export formats for ``confirm_extract``."""
    keyframes = JobStore(work_dir).load_keyframes()
    all_ids = [kf.frame_id for kf in keyframes]
    all_id_set = set(all_ids)
    unknown = [fid for fid in req_ids if fid not in all_id_set]
    if unknown:
        err = (
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "code": "unknown_frames", "params": {"frames": unknown[:10]}},
        )
        return err, [], [], []

    req_set = set(req_ids)
    if basis == "keep":
        keep_ids = [fid for fid in all_ids if fid in req_set]
    else:
        keep_ids = [fid for fid in all_ids if fid not in req_set]
    if not keep_ids:
        err = (
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "code": "empty_selection", "message_key": "fp.empty"},
        )
        return err, [], [], []

    try:
        norm_roi = normalize_roi_norm(raw_roi)
    except SelectionValidationError as exc:
        code = "roi_too_small" if "too small" in str(exc).lower() else "invalid_request"
        msg_key = "roi.toosmall" if code == "roi_too_small" else "err.generic"
        err = (HTTPStatus.BAD_REQUEST, {"ok": False, "code": code, "message_key": msg_key})
        return err, [], [], []

    if raw_formats is not None:
        if not isinstance(raw_formats, list) or not raw_formats:
            return (HTTPStatus.BAD_REQUEST, {"ok": False, "code": "invalid_request"}), [], [], []
        parsed_formats: list[ExportFormat] = []
        for item in raw_formats:
            try:
                parsed_formats.append(ExportFormat(str(item).strip().lower()))
            except ValueError:
                err = (
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "code": "format_unavailable", "params": {"fmt": str(item)}},
                )
                return err, [], [], []
    else:
        parsed_formats = list(default_formats)

    for fmt in parsed_formats:
        if fmt == ExportFormat.PDF:
            pdf_ok, pdf_reason = pdf_engine_available()
            if not pdf_ok:
                err = (
                    HTTPStatus.BAD_REQUEST,
                    {
                        "ok": False,
                        "code": "format_unavailable",
                        "message_key": "fmt.unavailable",
                        "params": {"fmt": "pdf", "reason": pdf_reason or "engine_missing"},
                    },
                )
                return err, [], [], []

    return None, keep_ids, norm_roi, parsed_formats


def stage_revision_patch_file(
    payload: dict[str, Any], work_dir: Path, validated_id: str
) -> Path:
    """Validate an incoming revision patch payload and atomically stage it to disk."""
    raw_patch = payload.get("patch")
    if not isinstance(raw_patch, dict):
        raise ValueError("'patch' must be a JSON object")
    if has_unsafe_json_keys(raw_patch):
        raise ValueError("Patch contains unsafe object keys")
    try:
        patch_obj = RevisionPatch.model_validate(raw_patch)
    except ValidationError as exc:
        msg = exc.errors()[0].get("msg", "validation failed")
        raise ValueError(f"Invalid revision patch: {msg}") from exc
    if patch_obj.job_id is not None and patch_obj.job_id != validated_id:
        raise ValueError(
            f"Patch job_id {patch_obj.job_id!r} does not match job {validated_id!r}"
        )
    patch_path = work_dir / f".studio_patch_{int(time.time() * 1000)}_{next_tmp_seq()}.json"
    atomic_write_json(patch_path, raw_patch, prefix=".patch")
    return patch_path


def prepare_resume_selection(
    work_dir: Path,
) -> tuple[tuple[int, dict[str, Any]] | None, list[str], list[float] | None]:
    """Load persisted keyframes and optional ``frame_selection.json`` for ``resume_job``."""
    keyframes = JobStore(work_dir).load_keyframes()
    if not keyframes:
        err = (
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "code": "empty_selection", "message_key": "fp.empty"},
        )
        return err, [], None
    keep_ids = [kf.frame_id for kf in keyframes]
    roi_norm: list[float] | None = None
    sel_path = work_dir / "frame_selection.json"
    if sel_path.is_file():
        try:
            sel = json.loads(sel_path.read_text(encoding="utf-8"))
            raw_keep = sel.get("keep_frame_ids")
            if isinstance(raw_keep, list) and raw_keep:
                valid_set = set(keep_ids)
                filtered = [str(fid) for fid in raw_keep if str(fid) in valid_set]
                if filtered:
                    keep_ids = filtered
            raw_roi = sel.get("roi_norm")
            if isinstance(raw_roi, list) and len(raw_roi) == 4:
                roi_norm = normalize_roi_norm(raw_roi)
        except (OSError, ValueError, SelectionValidationError):
            pass
    return None, keep_ids, roi_norm


def apply_rescan_roi_selection(
    work_dir: Path, norm_roi: list[float] | None
) -> None:
    """Persist ROI selection and mark ``state.db`` manifest as ``AWAITING_PICK``."""
    sel_path = work_dir / "frame_selection.json"
    existing_sel: dict[str, Any] = {}
    if sel_path.is_file():
        try:
            loaded = json.loads(sel_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_sel = loaded
        except (OSError, ValueError):
            existing_sel = {}
    if norm_roi is not None:
        existing_sel["roi_norm"] = list(norm_roi)
        atomic_write_json(sel_path, existing_sel, prefix=".sel")

    store = JobStore(work_dir)
    if store.load_manifest() is not None:
        store.update_manifest(status=JobStatus.AWAITING_PICK)


def update_manifest_for_control(
    work_dir: Path, *, allowed_statuses: set[JobStatus], target_status: JobStatus
) -> None:
    """Update persisted ``state.db`` status during ``cancel_job`` or ``pause_job``."""
    if not (work_dir / "state.db").is_file():
        return
    store = JobStore(work_dir)
    manifest = store.load_manifest()
    if manifest is not None and manifest.status in allowed_statuses:
        store.update_manifest(status=target_status)


def build_plan_only_response(
    pipeline: Any, validated_id: str, work_dir: Path
) -> dict[str, Any]:
    """Run zero-VLM ``plan_revision`` and format the Studio API payload."""
    plan = pipeline.plan_revision(None, job_id=validated_id, work_dir=work_dir)
    plan_dict = (
        plan.model_dump(mode="json", by_alias=True)
        if hasattr(plan, "model_dump")
        else plan
    )
    targets_count = (
        len(plan.targets)
        if hasattr(plan, "targets")
        else len(plan_dict.get("targets", []) if isinstance(plan_dict, dict) else [])
    )
    return {
        "ok": True,
        "mode": "plan_only",
        "job_id": validated_id,
        "targets_count": targets_count,
        "plan": plan_dict,
    }


def build_extract_from_scan_options(
    record: StudioJobRecord | None,
    *,
    keep_ids: list[str],
    roi_norm: list[float] | None,
    formats: Sequence[ExportFormat] | None,
    default_formats: Sequence[ExportFormat],
    default_lang: str,
) -> dict[str, Any]:
    """Assemble ``extract_from_scan`` options for ``confirm_extract`` and ``resume_job``."""
    eff_formats = (
        list(formats)
        if formats is not None
        else (
            list(record.options.get("formats") or default_formats)
            if record is not None
            else list(default_formats)
        )
    )
    return {
        "operation": "extract_from_scan",
        "keep_frame_ids": keep_ids,
        "roi_norm": roi_norm,
        "formats": eff_formats,
        "lang": record.options.get("lang") if record else default_lang,
        "enhance": record.options.get("enhance") if record else None,
        "generate_report": record.options.get("generate_report", True) if record else True,
        **extract_privacy_submission_options(record.options if record else None),
    }


def parse_optional_rescan_roi(
    payload: dict[str, Any] | None,
) -> tuple[tuple[int, dict[str, Any]] | None, list[float] | None]:
    """Validate optional ``roi_norm`` for ``rescan_job``."""
    body = payload if isinstance(payload, dict) else {}
    raw_roi = body.get("roi_norm")
    if raw_roi is None:
        return None, None
    try:
        return None, normalize_roi_norm(raw_roi)
    except SelectionValidationError as exc:
        code = "roi_too_small" if "too small" in str(exc).lower() else "invalid_request"
        msg_key = "roi.toosmall" if code == "roi_too_small" else "err.generic"
        err = (HTTPStatus.BAD_REQUEST, {"ok": False, "code": code, "message_key": msg_key})
        return err, None


def compute_confirm_total_batches(
    work_dir: Path, eff_rec: RecognitionConfig, keep_count: int
) -> int:
    """Compute batch count preview shown when ``confirm_extract`` returns 202."""
    manifest = JobStore(work_dir).load_manifest()
    detected_mode = manifest.detected_mode if manifest else MotionMode.AUTO
    batch_size = (
        eff_rec.batch_size_page
        if detected_mode == MotionMode.PAGE_FLIP
        else eff_rec.batch_size_scroll
    )
    return max(1, math.ceil(keep_count / max(1, batch_size)))


def cancel_tokens_and_cleanup_patches(
    active_tokens: Sequence[CancelToken], patch_paths: Sequence[Path]
) -> None:
    """Trigger shutdown cancellation on active tokens and unlink queued patch files."""
    for token in active_tokens:
        token.cancel(reason="shutdown", message="Server shutting down")
    for patch_path in patch_paths:
        try:
            patch_path.unlink(missing_ok=True)
        except OSError:
            pass


def validate_revision_target_state(
    work_dir: Path, validated_id: str, existing: StudioJobRecord | None
) -> None:
    """Ensure ``work_dir`` is an idle, single-document job ready for revision."""
    if existing is not None and existing.status in {"queued", "running"}:
        raise JobBusyError(f"Job {validated_id!r} is currently {existing.status}")
    existing_kind = existing.source_kind if existing is not None else None
    if existing_kind == "batch_collection" or (
        (work_dir / "batch_manifest.json").is_file()
        and not (work_dir / "merged_document.json").is_file()
    ):
        raise UnsupportedRevisionTargetError(
            "Batch collections cannot be revised as a whole; "
            "revise an individual child job under items/<child_job_id>."
        )
    if not work_dir.is_dir():
        raise RevisionNotFoundError(f"Job {validated_id!r} not found")
    if not (work_dir / "merged_document.json").is_file():
        raise RevisionNotFoundError(
            f"No merged_document.json found for job {validated_id!r}"
        )


def prepare_revision_enqueue(
    payload: dict[str, Any],
    *,
    mode: str,
    work_dir: Path,
    validated_id: str,
    base_api_key: str,
    default_lang: str,
) -> tuple[Path | None, tuple[str, ...], dict[str, Any]]:
    """Parse revision options, stage patch file if needed, and build enqueue opts."""
    common_opts = parse_common_job_options(payload, default_lang)
    patch_path = (
        stage_revision_patch_file(payload, work_dir, validated_id)
        if mode == "apply_patch"
        else None
    )
    known_secrets = tuple(
        _collect_known_secrets(base_api_key, common_opts["api_key"] or "")
    )
    rev_options: dict[str, Any] = {
        "operation": "revise_patch" if mode == "apply_patch" else "revise_vlm",
        "patch_path": str(patch_path) if patch_path is not None else None,
        "privacy_mode": payload.get("privacy_mode"),
        "privacy_policy": payload.get("privacy_policy"),
        **common_opts,
    }
    return patch_path, known_secrets, rev_options
