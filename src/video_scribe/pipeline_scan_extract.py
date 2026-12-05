"""Scanning, image-sequence ingestion, stage runners, and extract-from-scan logic."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from video_scribe.cancellation import CancelToken, raise_if_cancelled
from video_scribe.export import export_document
from video_scribe.ingest.dewarp import DEWARP_MODES, DewarpMode
from video_scribe.ingest.images import (
    IMAGE_SEQUENCE_CODEC,
    ImageSortMode,
    discover_images,
    ingest_image_sequence,
    probe_image_sequence,
    resolve_image_motion_mode,
    resolve_source_display_path,
)
from video_scribe.pipeline_common import (
    _PRE_EXTRACT_STAGES,
    _REVISABLE_STAGES,
    PipelineError,
    PipelineHost,
    PipelineResult,
    ScanResult,
    SelectionValidationError,
    _accepts_keyword,
    _is_full_roi,
    _plain_job_dir_name,
    _prepare_privacy_stage,
    _PrivacyRuntime,
    _record_scan_privacy_if_enabled,
    _roi_equal,
    _write_json_atomic,
    build_host_stitch_privacy_kwargs,
    make_job_id,
    normalize_roi_norm,
)
from video_scribe.pipeline_import_export import handle_job_error, image_keyframes_intact
from video_scribe.privacy.figure_reuse import (
    _opaque_source_id,
    build_local_clean_stitch_kwargs,
)
from video_scribe.privacy.gateway import authorization_grants_external_share
from video_scribe.privacy.models import PrivacyDecision, PrivacyPolicyError
from video_scribe.recognition.batcher import (
    BatchRecognizer,
    cache_fingerprint_matches,
    compute_recognition_cache_fingerprint,
    plan_batches,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    DiagramMode,
    MergedDocument,
    PrivacyViewMetadata,
)
from video_scribe.schemas.export import ExportOptions
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.privacy import ReasonCode
from video_scribe.schemas.video import KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore, utc_now_iso

_DEWARP_MODE_MAP: dict[str, DewarpMode] = {
    "auto": "auto",
    "on": "on",
    "off": "off",
}


def validate_image_sequence_ready(
    store: JobStore, manifest: JobManifest
) -> list[KeyframeRecord]:
    keyframes = store.load_keyframes()
    if (
        manifest.current_stage in _PRE_EXTRACT_STAGES
        or manifest.total_keyframes <= 0
        or len(keyframes) != manifest.total_keyframes
        or not image_keyframes_intact(keyframes, store.work_dir)
    ):
        raise PipelineError(
            f"Image-sequence keyframes in {store.work_dir} are incomplete or "
            "missing; re-run `video-scribe extract-images` or `scan-images`"
        )
    return keyframes

def _resolve_image_ingest_options(
    host: PipelineHost, dedup_burst: bool | None, dewarp: str | None
) -> tuple[bool, DewarpMode, int, float]:
    effective_dedup_burst = (
        host.config.ingest.photo_dedup_burst
        if dedup_burst is None
        else bool(dedup_burst)
    )
    raw_dewarp = (
        host.config.ingest.photo_dewarp if dewarp is None else str(dewarp).strip().lower()
    )
    effective_dewarp = _DEWARP_MODE_MAP.get(raw_dewarp)
    if effective_dewarp is None:
        raise ValueError(
            f"Invalid dewarp mode {dewarp!r}; expected one of {', '.join(DEWARP_MODES)}"
        )
    return (
        effective_dedup_burst,
        effective_dewarp,
        host.config.ingest.photo_burst_dhash_threshold,
        host.config.ingest.photo_burst_ssim_threshold,
    )

def _reuse_or_init_image_manifest(
    host: PipelineHost,
    *,
    resolved_work_dir: Path,
    resolved_job_id: str,
    meta: VideoMeta,
    mode: MotionMode,
    resolved_mode: MotionMode,
    ordered_count: int,
    effective_dedup_burst: bool,
) -> tuple[JobStore, JobManifest, list[KeyframeRecord] | None]:
    store = JobStore(resolved_work_dir)
    manifest = store.load_manifest()
    if manifest is None:
        now = utc_now_iso()
        manifest = JobManifest(
            job_id=resolved_job_id,
            video_meta=meta,
            requested_mode=mode,
            detected_mode=resolved_mode,
            current_stage=StageName.PROBE,
            status=JobStatus.RUNNING,
            created_at=now,
            updated_at=now,
        )
        store.save_manifest(manifest)
        return store, manifest, None

    if manifest.video_meta.codec != IMAGE_SEQUENCE_CODEC:
        raise PipelineError(
            f"Work directory {resolved_work_dir} belongs to a video job "
            f"(codec={manifest.video_meta.codec!r}), not an image sequence; "
            "choose a new --job-id/--work-dir"
        )
    if manifest.video_meta.sha256_head != meta.sha256_head:
        raise PipelineError(
            f"Work directory {resolved_work_dir} belongs to a different image "
            "sequence or sort order (sha256_head mismatch); choose a new "
            "--job-id/--work-dir"
        )
    existing = store.load_keyframes()
    if effective_dedup_burst:
        count_ok = (
            manifest.total_keyframes > 0
            and len(existing) == manifest.total_keyframes
            and len(existing) <= ordered_count
        )
    else:
        count_ok = len(existing) == ordered_count
    needs_ingest = (
        manifest.current_stage in _PRE_EXTRACT_STAGES
        or not count_ok
        or not host._image_keyframes_intact(existing, store.work_dir)
    )
    if not needs_ingest:
        manifest = manifest.model_copy(
            update={
                "requested_mode": mode,
                "status": JobStatus.RUNNING,
                "error_message": None,
                "updated_at": utc_now_iso(),
            }
        )
        store.save_manifest(manifest)
        return store, manifest, existing
    manifest = manifest.model_copy(
        update={
            "video_meta": meta,
            "requested_mode": mode,
            "status": JobStatus.RUNNING,
            "error_message": None,
            "updated_at": utc_now_iso(),
        }
    )
    store.save_manifest(manifest)
    return store, manifest, None

def prepare_image_sequence_job(
    host: PipelineHost,
    inputs: Sequence[Path],
    *,
    job_id: str | None,
    mode: MotionMode,
    sort_mode: ImageSortMode,
    recursive: bool,
    work_dir: Path | None,
    dedup_burst: bool | None = None,
    dewarp: str | None = None,
    cancel_token: CancelToken | None = None,
) -> tuple[JobStore, JobManifest, list[KeyframeRecord]]:
    """Validate, fingerprint, and atomically materialize an image-sequence job."""
    raise_if_cancelled(cancel_token)
    validated_job_id = _plain_job_dir_name(job_id) if job_id is not None else None
    effective_dedup_burst, effective_dewarp, dhash_threshold, ssim_threshold = (
        _resolve_image_ingest_options(host, dedup_burst, dewarp)
    )
    ordered_paths, effective_sort = discover_images(
        inputs, sort_mode=sort_mode, recursive=recursive
    )
    display_path = resolve_source_display_path(inputs, ordered_paths)
    meta = probe_image_sequence(
        ordered_paths,
        source_display_path=display_path,
        effective_sort=effective_sort,
        requested_mode=mode,
        dedup_burst=effective_dedup_burst,
        dewarp_mode=effective_dewarp,
        burst_dhash_threshold=dhash_threshold,
        burst_ssim_threshold=ssim_threshold,
    )
    resolved_mode = resolve_image_motion_mode(mode)
    resolved_job_id = validated_job_id or make_job_id(meta)
    resolved_work_dir = (
        Path(work_dir) if work_dir is not None else host.work_root / resolved_job_id
    )
    store, manifest, reused = _reuse_or_init_image_manifest(
        host,
        resolved_work_dir=resolved_work_dir,
        resolved_job_id=resolved_job_id,
        meta=meta,
        mode=mode,
        resolved_mode=resolved_mode,
        ordered_count=len(ordered_paths),
        effective_dedup_burst=effective_dedup_burst,
    )
    if reused is not None:
        return store, manifest, reused

    try:
        refreshed = store.update_manifest(
            current_stage=StageName.SCAN,
            status=JobStatus.RUNNING,
            total_keyframes=0,
            error_message=None,
        )
        if refreshed is not None:
            manifest = refreshed
        store.delete_keyframes_for_segment(0)
        if store.keyframes_dir.is_dir():
            for stale in store.keyframes_dir.glob("kf_*"):
                stale.unlink(missing_ok=True)
        host._progress(
            f"Stage 1-2: ingesting {len(ordered_paths)} image(s) "
            f"(sort={effective_sort}, mode={resolved_mode.value}, "
            f"dedup_burst={effective_dedup_burst}, dewarp={effective_dewarp})"
        )
        ingest_result = ingest_image_sequence(
            ordered_paths,
            store.work_dir,
            store,
            meta=meta,
            requested_mode=mode,
            dedup_burst=effective_dedup_burst,
            dewarp_mode=effective_dewarp,
            burst_dhash_threshold=dhash_threshold,
            burst_ssim_threshold=ssim_threshold,
            keyframe_format=host.config.ingest.photo_keyframe_format,
            progress=host._progress,
            cancel_token=cancel_token,
        )
        refreshed = store.update_manifest(
            video_meta=ingest_result.video_meta,
            current_stage=StageName.EXTRACT_FRAMES,
            detected_mode=ingest_result.detected_mode,
            total_keyframes=len(ingest_result.keyframes),
            roi=ingest_result.roi,
            last_completed_segment=0,
        )
        if refreshed is not None:
            manifest = refreshed
        return store, manifest, ingest_result.keyframes
    except Exception as exc:
        handle_job_error(store, exc, include_type_on_cancel=False)
        raise

def write_scan_batches_plan(
    host: PipelineHost,
    store: JobStore,
    manifest: JobManifest,
    keyframes: list[KeyframeRecord],
    *,
    source_path_str: str,
    final_status: JobStatus,
    progress_prefix: str,
    cancel_token: CancelToken | None = None,
) -> ScanResult:
    """Plan recognition batches from extracted keyframes and write ``batches_plan.json``."""
    try:
        raise_if_cancelled(cancel_token)
        detected_mode = manifest.detected_mode
        batch_size = (
            host.config.recognition.batch_size_scroll
            if detected_mode == MotionMode.SCROLL
            else host.config.recognition.batch_size_page
        )
        planned = plan_batches(keyframes, batch_size=batch_size)
        payload = {
            "job_id": manifest.job_id,
            "source_video": source_path_str,
            "detected_mode": detected_mode.value,
            "total_keyframes": len(keyframes),
            "batches": [
                {
                    "batch_id": batch.batch_id,
                    "batch_index": batch.batch_index,
                    "frame_ids": [record.frame_id for record in batch.keyframes],
                    "image_paths": [record.image_path for record in batch.keyframes],
                    "timestamps_sec": [
                        record.timestamp_sec for record in batch.keyframes
                    ],
                }
                for batch in planned
            ],
        }
        plan_path = store.work_dir / "batches_plan.json"
        _write_json_atomic(plan_path, payload)
        _record_scan_privacy_if_enabled(host, store, manifest)
        raise_if_cancelled(cancel_token)
        refreshed = store.update_manifest(
            current_stage=StageName.EXTRACT_FRAMES,
            status=final_status,
            total_keyframes=len(keyframes),
            total_batches=len(planned),
            roi=manifest.roi,
            detected_mode=detected_mode,
        )
        if refreshed is not None:
            manifest = refreshed
    except Exception as exc:
        handle_job_error(store, exc, include_type_on_cancel=False)
        raise

    host._progress(f"{progress_prefix} -> {len(planned)} batches ({plan_path})")
    return ScanResult(
        job_id=manifest.job_id, work_dir=store.work_dir,
        manifest=manifest, keyframes=keyframes, plan_path=plan_path,
    )

def effective_keyframes_for_roi(
    store: JobStore,
    keyframes: Sequence[KeyframeRecord],
    roi_norm: Sequence[float],
) -> list[KeyframeRecord]:
    """Return copies of ``keyframes``, cropped non-destructively for non-full ROI."""
    if _is_full_roi(roi_norm):
        return [kf.model_copy(deep=True) for kf in keyframes]

    selected_dir = store.work_dir / "selected_frames"
    selected_dir.mkdir(parents=True, exist_ok=True)
    cropped_records: list[KeyframeRecord] = []
    for kf in keyframes:
        src_path = Path(kf.image_path)
        if not src_path.is_file():
            raise PipelineError(f"Keyframe image missing: {src_path}")
        dest_path = selected_dir / f"{kf.frame_id}.png"
        with Image.open(src_path) as opened:
            rgb = opened.convert("RGB")
            width, height = rgb.size
            left = max(0, min(width - 1, int(round(roi_norm[0] * width))))
            top = max(0, min(height - 1, int(round(roi_norm[1] * height))))
            right = max(left + 1, min(width, int(round(roi_norm[2] * width))))
            bottom = max(top + 1, min(height, int(round(roi_norm[3] * height))))
            cropped = rgb.crop((left, top, right, bottom))
            cw, ch = cropped.size
            tmp_path = selected_dir / f".{kf.frame_id}.{os.getpid()}.tmp.png"
            try:
                cropped.save(tmp_path, format="PNG")
                for attempt in range(3):
                    try:
                        os.replace(tmp_path, dest_path)
                        break
                    except PermissionError:
                        if attempt == 2:
                            raise
                        time.sleep(0.05)
            finally:
                tmp_path.unlink(missing_ok=True)
        cropped_records.append(
            kf.model_copy(
                update={
                    "image_path": str(dest_path),
                    "width": cw,
                    "height": ch,
                }
            )
        )
    return cropped_records

def run_recognition_stage_with_reuse_flag(
    host: PipelineHost,
    store: JobStore,
    manifest: JobManifest,
    keyframes: list[KeyframeRecord],
    *,
    invalidate_cache: bool = False,
    stage_label: str = "Stage 3: preparing keyframe batches",
    photo_enhance: str | None = None,
    cancel_token: CancelToken | None = None,
    privacy_runtime: _PrivacyRuntime | None = None,
) -> tuple[list[BatchRecognitionResult], JobManifest, bool]:
    """Run or reuse Stage 3, also reporting whether every batch was cached."""
    host._progress(stage_label)
    config = host._effective_recognition_config()
    if photo_enhance is not None:
        config = config.model_copy(
            update={"photo_enhance": str(photo_enhance).strip().lower()}
        )
    privacy_runtime = privacy_runtime or _prepare_privacy_stage(
        host, store, manifest, keyframes, cancel_token=cancel_token
    )
    privacy_on = privacy_runtime is not None
    expected_fingerprint = compute_recognition_cache_fingerprint(
        config,
        privacy_context=privacy_runtime.context if privacy_runtime is not None else None,
    )
    batch_size = (
        config.batch_size_page
        if manifest.detected_mode == MotionMode.PAGE_FLIP
        else config.batch_size_scroll
    )
    plans = plan_batches(keyframes, batch_size=batch_size)
    cached_by_id = {batch.batch_id: batch for batch in store.load_batches()}
    fully_cached = (
        not invalidate_cache
        and bool(plans)
        and len(cached_by_id) == len(plans)
        and all(
            (cached := cached_by_id.get(plan.batch_id)) is not None
            and cached.batch_index == plan.batch_index
            and cached.frame_ids == [record.frame_id for record in plan.keyframes]
            and cache_fingerprint_matches(
                cached.cache_fingerprint,
                expected_fingerprint,
                allow_legacy_unfingerprinted=not privacy_on,
            )
            for plan in plans
        )
    )
    if fully_cached:
        batches = [cached_by_id[plan.batch_id] for plan in plans]
        host._progress(f"Stage 3: reusing {len(batches)} cached batches (no VLM calls)")
    else:
        if host.recognizer is not None:
            if privacy_on:
                raise PrivacyPolicyError(
                    "Privacy mode refuses an injected, unverified recognizer backend",
                    reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                    decision=PrivacyDecision.BLOCK,
                )
            backend = host.recognizer
        elif privacy_on:
            assert privacy_runtime is not None
            backend = host._build_recognizer(
                photo_enhance=photo_enhance,
                privacy_gateway=privacy_runtime.gateway,
                privacy_authorization=privacy_runtime.authorization,
                privacy_context=privacy_runtime.context,
                privacy_validator=privacy_runtime.validator,
                source_classification=privacy_runtime.source_classification,
                sanitized_artifacts=privacy_runtime.artifacts,
                cancel_token=cancel_token,
            )
        elif _accepts_keyword(host._build_recognizer, "photo_enhance"):
            backend = host._build_recognizer(photo_enhance=photo_enhance)
        else:
            backend = host._build_recognizer()
        batcher = BatchRecognizer(
            backend,
            store,
            config,
            detected_mode=manifest.detected_mode,
            progress=host._progress,
            cancel_token=cancel_token,
            cache_fingerprint=expected_fingerprint,
            privacy_context=privacy_runtime.context if privacy_runtime else None,
            privacy_enabled=privacy_on,
        )
        batches = batcher.run(keyframes)
    raise_if_cancelled(cancel_token)
    refreshed = store.update_manifest(
        current_stage=StageName.RECOGNIZE,
        total_batches=len(batches),
        completed_batches=len(batches),
    )
    if refreshed is not None:
        manifest = refreshed
    return batches, manifest, fully_cached

def run_recognition_stage(
    host: PipelineHost,
    store: JobStore,
    manifest: JobManifest,
    keyframes: list[KeyframeRecord],
    *,
    invalidate_cache: bool = False,
    stage_label: str = "Stage 3: preparing keyframe batches",
    photo_enhance: str | None = None,
    cancel_token: CancelToken | None = None,
    privacy_runtime: _PrivacyRuntime | None = None,
) -> tuple[list[BatchRecognitionResult], JobManifest]:
    """Run or reuse Stage 3 keyframe batch recognition."""
    batches, manifest, _reused_all = run_recognition_stage_with_reuse_flag(
        host,
        store,
        manifest,
        keyframes,
        invalidate_cache=invalidate_cache,
        stage_label=stage_label,
        photo_enhance=photo_enhance,
        cancel_token=cancel_token,
        privacy_runtime=privacy_runtime,
    )
    return batches, manifest


def _privacy_view_shareability(
    privacy_runtime: _PrivacyRuntime,
) -> tuple[bool, Literal["local_pipeline", "cloud_sanitized"]]:
    """Return (shareable_external, origin_kind) for a stitched privacy document."""
    shareable = authorization_grants_external_share(
        privacy_runtime.gateway, privacy_runtime.authorization,
        privacy_runtime.source_classification
    )
    return shareable, ("cloud_sanitized" if shareable else "local_pipeline")


def run_stitching_stage(
    host: PipelineHost,
    store: JobStore,
    manifest: JobManifest,
    keyframes: list[KeyframeRecord],
    batches: list[BatchRecognitionResult],
    *,
    source_video: str,
    diagram_mode: DiagramMode,
    enhance_mode: str,
    reuse_stored_document: bool = False,
    stage_label: str = "Stage 4: stitching document blocks",
    cancel_token: CancelToken | None = None,
    privacy_runtime: _PrivacyRuntime | None = None,
    export_options: ExportOptions | None = None,
) -> tuple[MergedDocument, JobManifest]:
    """Run or reuse Stage 4 document stitching and save merged IR."""
    host._progress(stage_label)
    raise_if_cancelled(cancel_token)
    if reuse_stored_document:
        existing = store.load_merged_document()
        if existing is not None:
            host._progress("Stage 4: reusing stored merged document")
            return existing, manifest
    privacy_runtime = privacy_runtime or _prepare_privacy_stage(
        host, store, manifest, keyframes, cancel_token=cancel_token
    )
    try:
        stitcher_privacy: dict[str, Any] = {}
        if privacy_runtime is not None:
            stitcher_privacy = {
                "privacy_gateway": privacy_runtime.gateway,
                "privacy_authorization": privacy_runtime.authorization,
                "privacy_context": privacy_runtime.context,
                "privacy_validator": privacy_runtime.validator,
                "source_classification": privacy_runtime.source_classification,
            }
        stitcher = host._build_stitcher(
            cancel_token=cancel_token, **stitcher_privacy
        )
        stitch_kwargs: dict[str, Any] = {
            "job_id": manifest.job_id,
            "source_video": source_video,
            "detected_mode": manifest.detected_mode,
            "keyframes_by_id": {record.frame_id: record for record in keyframes},
            "assets_dir": store.assets_dir,
            "diagram_mode": diagram_mode,
        }
        if _accepts_keyword(stitcher.stitch, "photo_enhance"):
            stitch_kwargs["photo_enhance"] = enhance_mode
        if privacy_runtime is not None:
            shareable, origin_kind = _privacy_view_shareability(privacy_runtime)
            stitch_kwargs["privacy_view"] = PrivacyViewMetadata(
                view_kind="sanitized",
                policy_fingerprint=privacy_runtime.policy_fingerprint,
                restored=False,
                shareable_external=shareable,
                origin_kind=origin_kind,
            )
            stitch_kwargs["z1_frame_paths"] = dict(privacy_runtime.z1_frame_paths)
            stitch_kwargs["opaque_source_id"] = _opaque_source_id(manifest.job_id, source_video)
            stitch_kwargs.update(
                build_host_stitch_privacy_kwargs(host, store, manifest.job_id, privacy_runtime)
            )
        else:
            effective_export = (
                export_options if export_options is not None else host.config.export
            )
            prefer_clean_z1 = bool(
                getattr(effective_export, "prefer_clean_z1_figures", True)
            )
            stitch_kwargs.update(
                build_local_clean_stitch_kwargs(
                    store,
                    manifest.job_id,
                    host.config.privacy,
                    stitcher.stitch,
                    prefer_clean_z1=prefer_clean_z1,
                    accepts_keyword_fn=_accepts_keyword,
                )
            )
        stitched = stitcher.stitch(batches, **stitch_kwargs)
    finally:
        if host._active_arbiter is not None:
            host._active_arbiter.close()
            host._active_arbiter = None
    decisions: list[Any] = []
    if isinstance(stitched, tuple):
        document, decisions = stitched
    else:
        document = stitched
    store.save_merged_document(document)
    host._write_stitch_decisions(store, decisions)
    refreshed = store.update_manifest(current_stage=StageName.STITCH)
    if refreshed is not None:
        manifest = refreshed
    return document, manifest

def continue_job(
    host: PipelineHost,
    store: JobStore,
    manifest: JobManifest,
    video_path: Path,
    *,
    output_dir: Path | None,
    photo_enhance: str | None = None,
    cancel_token: CancelToken | None = None,
) -> PipelineResult:
    """Continue a job from keyframes through recognition, stitch, and export."""
    enhance_mode = (
        photo_enhance if photo_enhance is not None else host.config.ingest.photo_enhance
    )
    prior_stage = manifest.current_stage
    try:
        keyframes, manifest = host._ensure_keyframes(
            store, manifest, video_path, cancel_token=cancel_token
        )
        raise_if_cancelled(cancel_token)
        privacy_runtime = _prepare_privacy_stage(
            host, store, manifest, keyframes, cancel_token=cancel_token
        )
        batches, manifest, reused_all = run_recognition_stage_with_reuse_flag(
            host,
            store,
            manifest,
            keyframes,
            photo_enhance=photo_enhance,
            cancel_token=cancel_token,
            privacy_runtime=privacy_runtime,
        )
        document, manifest = run_stitching_stage(
            host,
            store,
            manifest,
            keyframes,
            batches,
            source_video=str(video_path),
            diagram_mode=host.config.export.diagram_mode,
            enhance_mode=enhance_mode,
            reuse_stored_document=(
                prior_stage in _REVISABLE_STAGES and reused_all
            ),
            cancel_token=cancel_token,
            privacy_runtime=privacy_runtime,
        )
        host._progress("Stage 5: exporting Markdown/Word/JSON")
        raise_if_cancelled(cancel_token)
        target = Path(output_dir) if output_dir is not None else store.work_dir / "output"
        export_result = export_document(
            document,
            target,
            host.config.export,
            source_assets_dir=store.assets_dir,
            cancel_token=cancel_token,
        )
        raise_if_cancelled(cancel_token)
        refreshed = store.update_manifest(
            current_stage=StageName.DONE,
            status=JobStatus.COMPLETED,
            error_message=None,
            total_keyframes=len(keyframes),
            total_batches=len(batches),
            completed_batches=len(batches),
        )
        if refreshed is not None:
            manifest = refreshed
        host._progress(f"Done: {len(document.blocks)} blocks -> {target}")
        return PipelineResult(
            job_id=manifest.job_id,
            work_dir=store.work_dir,
            manifest=manifest,
            keyframes=keyframes,
            batches=batches,
            document=document,
            export_result=export_result,
        )
    except Exception as exc:
        handle_job_error(store, exc, include_type_on_cancel=True)
        raise

def _validate_and_persist_frame_selection(
    store: JobStore,
    keep_frame_ids: Sequence[str],
    roi_norm: Sequence[float] | None,
) -> tuple[list[KeyframeRecord], list[float], bool]:
    all_keyframes = store.load_keyframes()
    if not all_keyframes:
        raise PipelineError(f"No scanned keyframes found in {store.work_dir}")
    ordered_ids = list(
        dict.fromkeys(str(fid).strip() for fid in keep_frame_ids if str(fid).strip())
    )
    if not ordered_ids:
        raise SelectionValidationError("keep_frame_ids must not be empty")
    by_id = {kf.frame_id: kf for kf in all_keyframes}
    unknown = [fid for fid in ordered_ids if fid not in by_id]
    if unknown:
        raise SelectionValidationError("Unknown frame_id(s): " + ", ".join(unknown[:20]))
    keep_set = set(ordered_ids)
    selected_keyframes = [kf for kf in all_keyframes if kf.frame_id in keep_set]
    norm_roi = normalize_roi_norm(roi_norm)

    selection_path = store.work_dir / "frame_selection.json"
    prev_recognized_roi: list[float] | None = None
    if selection_path.is_file():
        try:
            prev_raw = json.loads(selection_path.read_text(encoding="utf-8-sig"))
            if isinstance(prev_raw, dict) and isinstance(
                prev_raw.get("recognized_roi_norm"), list
            ):
                prev_recognized_roi = [
                    float(x) for x in prev_raw["recognized_roi_norm"]
                ]
        except (OSError, ValueError, TypeError):
            prev_recognized_roi = None

    invalidate_batches = (
        (prev_recognized_roi is None and not _is_full_roi(norm_roi))
        or (
            prev_recognized_roi is not None
            and not _roi_equal(prev_recognized_roi, norm_roi)
        )
    )
    if invalidate_batches:
        store.delete_batches_from_index(0)

    _write_json_atomic(
        selection_path,
        {
            "keep_frame_ids": [kf.frame_id for kf in selected_keyframes],
            "roi_norm": norm_roi,
            "recognized_roi_norm": norm_roi,
        },
    )
    return selected_keyframes, norm_roi, invalidate_batches

def extract_from_scan(
    host: PipelineHost,
    job_id: str | None = None,
    *,
    work_dir: Path | None = None,
    keep_frame_ids: Sequence[str],
    roi_norm: Sequence[float] | None = None,
    output_dir: Path | None = None,
    export_options: ExportOptions | None = None,
    isolate_format_errors: bool = False,
    generate_report: bool = True,
    report_lang: str = "zh",
    photo_enhance: str | None = None,
    cancel_token: CancelToken | None = None,
) -> PipelineResult:
    """Resume a scanned job from user-selected frames and normalized ROI."""
    raise_if_cancelled(cancel_token)
    resolved_dir = host._resolve_existing_job_dir(job_id, work_dir)
    store = JobStore(resolved_dir)
    manifest = store.load_manifest()
    if manifest is None:
        raise PipelineError(f"No job manifest found in {store.work_dir}")
    selected_keyframes, norm_roi, invalidate_batches = (
        _validate_and_persist_frame_selection(store, keep_frame_ids, roi_norm)
    )
    refreshed = store.update_manifest(
        current_stage=StageName.RECOGNIZE,
        status=JobStatus.RUNNING,
        error_message=None,
    )
    if refreshed is not None:
        manifest = refreshed

    enhance_mode = (
        photo_enhance if photo_enhance is not None else host.config.ingest.photo_enhance
    )
    effective_export_opts = (
        export_options if export_options is not None else host.config.export
    )
    target = Path(output_dir) if output_dir is not None else store.work_dir / "output"

    try:
        effective_keyframes = host._effective_keyframes_for_roi(
            store, selected_keyframes, norm_roi
        )
        batches, manifest = run_recognition_stage(
            host,
            store,
            manifest,
            effective_keyframes,
            invalidate_cache=invalidate_batches,
            stage_label="Stage 3: preparing selected keyframe batches",
            photo_enhance=photo_enhance,
            cancel_token=cancel_token,
        )
        document, manifest = run_stitching_stage(
            host,
            store,
            manifest,
            effective_keyframes,
            batches,
            source_video=manifest.video_meta.path,
            diagram_mode=effective_export_opts.diagram_mode,
            enhance_mode=enhance_mode,
            reuse_stored_document=False,
            stage_label="Stage 4: stitching selected document blocks",
            cancel_token=cancel_token,
            export_options=effective_export_opts,
        )
        host._progress("Stage 5: exporting selected document formats")
        raise_if_cancelled(cancel_token)
        export_result = export_document(
            document,
            target,
            effective_export_opts,
            source_assets_dir=store.assets_dir,
            isolate_format_errors=isolate_format_errors,
            cancel_token=cancel_token,
        )
        host._record_export_artifacts(
            store.work_dir, export_result, merge_existing=False
        )
        if (
            isolate_format_errors
            and export_result.artifacts
            and all(art.engine == "failed" for art in export_result.artifacts)
        ):
            raise PipelineError("All requested export formats failed")

        raise_if_cancelled(cancel_token)
        refreshed = store.update_manifest(
            current_stage=StageName.DONE,
            status=JobStatus.COMPLETED,
            error_message=None,
            total_keyframes=len(effective_keyframes),
            total_batches=len(batches),
            completed_batches=len(batches),
        )
        if refreshed is not None:
            manifest = refreshed

        if generate_report:
            raise_if_cancelled(cancel_token)
            host.generate_report(
                manifest.job_id,
                work_dir=store.work_dir,
                output_dir=target,
                locale=report_lang,
            )

        host._progress(f"Done: {len(document.blocks)} blocks -> {target}")
        return PipelineResult(
            job_id=manifest.job_id,
            work_dir=store.work_dir,
            manifest=manifest,
            keyframes=effective_keyframes,
            batches=batches,
            document=document,
            export_result=export_result,
        )
    except Exception as exc:
        handle_job_error(store, exc, include_type_on_cancel=True)
        raise
