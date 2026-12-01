"""Top-level orchestration of probe, scan, recognition, stitch, and export."""

from __future__ import annotations

import inspect
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from PIL import Image
from pydantic import ValidationError

from video_scribe.batch import BatchCollectionResult, run_batch_collection
from video_scribe.cancellation import CancelToken, JobCancelledError, raise_if_cancelled
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.export import (
    ReportArtifact,
    export_document,
    export_inspection_report,
)
from video_scribe.ingest.dewarp import DEWARP_MODES, DewarpMode
from video_scribe.ingest.enhance import EnhanceMode, enhance_pil_image
from video_scribe.ingest.extractor import (
    ExtractionOutcome,
    RoiDetectorFn,
    extract_keyframes,
    inspect_video,
    plan_segments,
)
from video_scribe.ingest.images import (
    IMAGE_SEQUENCE_CODEC,
    ImageSortMode,
    discover_images,
    ingest_image_sequence,
    probe_image_sequence,
    resolve_image_motion_mode,
    resolve_source_display_path,
)
from video_scribe.ingest.probe import probe_video
from video_scribe.ingest.subtitles import AudioTranscriberFn
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.recognition.batcher import BatchRecognizer, plan_batches
from video_scribe.recognition.openai_vlm import (
    OpenAIVLMRecognizer,
    SyncOpenAIBoundaryArbiter,
    is_local_endpoint,
    recognition_is_configured,
)
from video_scribe.recognition.sidecar import SidecarRecognizer
from video_scribe.revision import (
    REVISION_PATCH_SCHEMA,
    BlockPatch,
    BlockReviserFn,
    OpenAIBlockReviser,
    RevisionCache,
    RevisionError,
    RevisionHistoryEntry,
    RevisionPatch,
    RevisionPlan,
    RevisionRequest,
    apply_patch_to_document,
    build_revision_plan,
    cache_key,
    default_review_path,
    extract_actionable_items,
    load_review_document,
    load_revision_history,
    load_revision_patch,
    record_revision,
    save_revision_history,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions, ExportResult
from video_scribe.schemas.pipeline import (
    InspectReport,
    JobManifest,
    JobStatus,
    StageName,
    StitchDecision,
)
from video_scribe.schemas.video import KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore, utc_now_iso


class PipelineError(RuntimeError):
    """Raised when the pipeline cannot continue in a safe, resumable way."""


class RecognitionNotConfiguredError(PipelineError):
    """Raised when no VLM backend or API key is available."""


class SelectionValidationError(PipelineError, ValueError):
    """Raised when frame selection or ROI coordinates are invalid."""


def normalize_roi_norm(roi_norm: Sequence[float] | None) -> list[float]:
    """Clip normalized ``[x0, y0, x1, y1]`` to ``[0, 1]`` and validate minimum size."""
    if roi_norm is None:
        return [0.0, 0.0, 1.0, 1.0]
    if len(roi_norm) != 4:
        raise SelectionValidationError("roi_norm must have exactly 4 coordinates")
    vals: list[float] = []
    for raw in roi_norm:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise SelectionValidationError("roi_norm coordinates must be numeric")
        v = float(raw)
        if v != v:  # NaN
            raise SelectionValidationError("roi_norm coordinates must not be NaN")
        vals.append(max(0.0, min(1.0, v)))
    x0, x1 = sorted((vals[0], vals[2]))
    y0, y1 = sorted((vals[1], vals[3]))
    if (x1 - x0) < 0.05 or (y1 - y0) < 0.05:
        raise SelectionValidationError(
            "ROI too small: width and height must each be at least 0.05"
        )
    return [round(x0, 6), round(y0, 6), round(x1, 6), round(y1, 6)]


def _is_full_roi(roi_norm: Sequence[float], tol: float = 1e-5) -> bool:
    return (
        len(roi_norm) == 4
        and roi_norm[0] <= tol
        and roi_norm[1] <= tol
        and roi_norm[2] >= 1.0 - tol
        and roi_norm[3] >= 1.0 - tol
    )


def _roi_equal(a: Sequence[float] | None, b: Sequence[float] | None, tol: float = 1e-5) -> bool:
    if a is None or b is None or len(a) != 4 or len(b) != 4:
        return False
    return all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b, strict=True))


@dataclass(slots=True)
class PipelineResult:
    job_id: str
    work_dir: Path
    manifest: JobManifest
    keyframes: list[KeyframeRecord]
    batches: list[BatchRecognitionResult]
    document: MergedDocument
    export_result: ExportResult


@dataclass(slots=True)
class ScanResult:
    job_id: str
    work_dir: Path
    manifest: JobManifest
    keyframes: list[KeyframeRecord]
    plan_path: Path


@dataclass(slots=True)
class RevisionApplyResult:
    job_id: str
    work_dir: Path
    revision_id: str | None
    source: str
    applied_block_ids: list[str]
    deleted_block_ids: list[str]
    recropped_block_ids: list[str]
    cached_block_ids: list[str]
    warnings: list[str]
    document: MergedDocument
    history_path: Path | None
    export_result: ExportResult | None
    report_artifact: ReportArtifact | None


_REVISABLE_STAGES = frozenset(
    {StageName.STITCH, StageName.EXPORT, StageName.DONE}
)
_PRE_EXTRACT_STAGES = frozenset(
    {StageName.INIT, StageName.PROBE, StageName.SCAN}
)


def _plain_job_dir_name(value: str) -> str:
    """Validate a job id that will be joined onto the work root."""
    name = value.strip()
    if not name:
        raise PipelineError("Job id must not be empty")
    if name in {".", ".."} or any(char in name for char in ("/", "\\", "\x00")):
        raise PipelineError(
            f"Unsafe job id {value!r}: must be a plain directory name"
        )
    if Path(name).anchor or Path(name).is_absolute():
        raise PipelineError(
            f"Unsafe job id {value!r}: must be a plain directory name"
        )
    return name


def _accepts_keyword(func: Callable[..., Any], name: str) -> bool:
    """True when ``func`` declares ``name`` or accepts arbitrary keyword args."""
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return True
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON via a unique temp file + ``os.replace`` to avoid torn plans."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{id(payload)}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        temporary.write_text(text, encoding="utf-8")
        for attempt in range(3):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # Windows readers (antivirus/indexers) can briefly lock the target.
                if attempt == 2:
                    raise
                time.sleep(0.05)
    finally:
        temporary.unlink(missing_ok=True)


def _coerce_batch_entries(raw: Any, source: Path) -> list[Any]:
    """Normalize a JSON document into a list of batch payload objects."""
    if isinstance(raw, dict) and "batches" in raw:
        raw = raw["batches"]
    if isinstance(raw, dict):
        entries: list[Any] = [raw]
    elif isinstance(raw, list):
        entries = raw
    else:
        raise PipelineError(f"Unsupported batch JSON structure in {source}")
    if not entries:
        raise PipelineError(f"No batches found in {source}")
    return entries


def make_job_id(meta: VideoMeta) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    fingerprint = (meta.sha256_head or "unknown")[:8]
    return f"job_{stamp}_{fingerprint}"


class VideoScribePipeline:
    """Wires Stage 0-6 with resumable state and injectable Track A dependencies."""

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        work_root: Path | None = None,
        recognizer: RecognizerBackend | None = None,
        detector_factory: Callable[..., Any] | None = None,
        roi_detector: RoiDetectorFn | None = None,
        stitcher_factory: Callable[..., Any] | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config if config is not None else AppConfig()
        self.work_root = Path(work_root) if work_root is not None else Path("work")
        self.recognizer = recognizer
        self.detector_factory = detector_factory
        self.roi_detector = roi_detector
        self.stitcher_factory = stitcher_factory
        self._progress = progress or (lambda _message: None)
        self._active_arbiter: SyncOpenAIBoundaryArbiter | None = None

    # ------------------------------------------------------------------ public API
    def inspect(
        self,
        video_path: Path,
        *,
        roi_preview_path: Path | None = None,
    ) -> InspectReport:
        return inspect_video(
            video_path,
            self.config,
            save_roi_preview_path=roi_preview_path,
            roi_detector=self.roi_detector,
            progress=self._progress,
        )

    def extract(
        self,
        video_path: Path,
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.AUTO,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        photo_enhance: str | None = None,
        cancel_token: CancelToken | None = None,
    ) -> PipelineResult:
        raise_if_cancelled(cancel_token)
        path = Path(video_path)
        meta = probe_video(path)
        resolved_job_id = job_id or make_job_id(meta)
        resolved_work_dir = (
            Path(work_dir) if work_dir is not None else self.work_root / resolved_job_id
        )
        store = JobStore(resolved_work_dir)
        manifest = store.load_manifest()
        if manifest is not None:
            previous_sha = manifest.video_meta.sha256_head
            if previous_sha and meta.sha256_head and previous_sha != meta.sha256_head:
                raise PipelineError(
                    f"Work directory {resolved_work_dir} belongs to a different video "
                    f"(sha256_head mismatch); choose a new --job-id/--work-dir"
                )
            manifest = manifest.model_copy(
                update={
                    "video_meta": meta,
                    "requested_mode": mode,
                    "status": JobStatus.RUNNING,
                    "error_message": None,
                    "updated_at": utc_now_iso(),
                }
            )
        else:
            now = utc_now_iso()
            manifest = JobManifest(
                job_id=resolved_job_id,
                video_meta=meta,
                requested_mode=mode,
                detected_mode=MotionMode.AUTO,
                current_stage=StageName.PROBE,
                status=JobStatus.RUNNING,
                created_at=now,
                updated_at=now,
            )
        store.save_manifest(manifest)
        return self._continue(
            store,
            manifest,
            path,
            output_dir=output_dir,
            photo_enhance=photo_enhance,
            cancel_token=cancel_token,
        )

    def scan(
        self,
        video_path: Path,
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.AUTO,
        work_dir: Path | None = None,
        final_status: JobStatus = JobStatus.PAUSED,
        cancel_token: CancelToken | None = None,
    ) -> ScanResult:
        """Run Stages 1-2 only and write a batch plan for an external VLM run."""
        path = Path(video_path)
        raise_if_cancelled(cancel_token)
        meta = probe_video(path)
        resolved_job_id = job_id or make_job_id(meta)
        resolved_work_dir = (
            Path(work_dir) if work_dir is not None else self.work_root / resolved_job_id
        )
        store = JobStore(resolved_work_dir)
        manifest = store.load_manifest()
        if manifest is not None:
            previous_sha = manifest.video_meta.sha256_head
            if previous_sha and meta.sha256_head and previous_sha != meta.sha256_head:
                raise PipelineError(
                    f"Work directory {resolved_work_dir} belongs to a different video "
                    f"(sha256_head mismatch); choose a new --job-id/--work-dir"
                )
            manifest = manifest.model_copy(
                update={
                    "video_meta": meta,
                    "requested_mode": mode,
                    "status": JobStatus.RUNNING,
                    "error_message": None,
                    "updated_at": utc_now_iso(),
                }
            )
        else:
            now = utc_now_iso()
            manifest = JobManifest(
                job_id=resolved_job_id,
                video_meta=meta,
                requested_mode=mode,
                detected_mode=MotionMode.AUTO,
                current_stage=StageName.PROBE,
                status=JobStatus.RUNNING,
                created_at=now,
                updated_at=now,
            )
        store.save_manifest(manifest)

        try:
            keyframes, manifest = self._ensure_keyframes(
                store, manifest, path, cancel_token=cancel_token
            )
            raise_if_cancelled(cancel_token)
            detected_mode = manifest.detected_mode
            batch_size = (
                self.config.recognition.batch_size_scroll
                if detected_mode == MotionMode.SCROLL
                else self.config.recognition.batch_size_page
            )
            planned = plan_batches(keyframes, batch_size=batch_size)
            payload = {
                "job_id": manifest.job_id,
                "source_video": str(path),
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
        except JobCancelledError as exc:
            store.update_manifest(
                status=(
                    JobStatus.PAUSED
                    if exc.reason == "paused"
                    else JobStatus.CANCELLED
                ),
                error_message=str(exc)[:2000],
            )
            raise
        except Exception as exc:
            store.update_manifest(
                status=JobStatus.FAILED,
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise

        self._progress(
            f"Scan complete: {len(keyframes)} keyframes -> "
            f"{len(planned)} batches ({plan_path})"
        )
        return ScanResult(
            job_id=manifest.job_id,
            work_dir=store.work_dir,
            manifest=manifest,
            keyframes=keyframes,
            plan_path=plan_path,
        )

    def _prepare_image_sequence_job(
        self,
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
        effective_dedup_burst = (
            self.config.ingest.photo_dedup_burst
            if dedup_burst is None
            else bool(dedup_burst)
        )
        raw_dewarp = (
            self.config.ingest.photo_dewarp
            if dewarp is None
            else str(dewarp).strip().lower()
        )
        if raw_dewarp not in DEWARP_MODES:
            raise ValueError(
                f"Invalid dewarp mode {dewarp!r}; expected one of {', '.join(DEWARP_MODES)}"
            )
        effective_dewarp: DewarpMode = raw_dewarp  # type: ignore[assignment]
        dhash_threshold = self.config.ingest.photo_burst_dhash_threshold
        ssim_threshold = self.config.ingest.photo_burst_ssim_threshold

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
            Path(work_dir) if work_dir is not None else self.work_root / resolved_job_id
        )
        store = JobStore(resolved_work_dir)
        manifest = store.load_manifest()
        if manifest is not None:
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
                    and len(existing) <= len(ordered_paths)
                )
            else:
                count_ok = len(existing) == len(ordered_paths)
            needs_ingest = (
                manifest.current_stage in _PRE_EXTRACT_STAGES
                or not count_ok
                or not self._image_keyframes_intact(existing, store.work_dir)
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
        else:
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

            self._progress(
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
                keyframe_format=self.config.ingest.photo_keyframe_format,
                progress=self._progress,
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
        except JobCancelledError as exc:
            store.update_manifest(
                status=(
                    JobStatus.PAUSED
                    if exc.reason == "paused"
                    else JobStatus.CANCELLED
                ),
                error_message=str(exc)[:2000],
            )
            raise
        except Exception as exc:
            store.update_manifest(
                status=JobStatus.FAILED,
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise

    def extract_images(
        self,
        inputs: Sequence[Path],
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.PAGE_FLIP,
        sort_mode: ImageSortMode = "auto",
        recursive: bool = False,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        photo_enhance: str | None = None,
        dedup_burst: bool | None = None,
        dewarp: str | None = None,
        cancel_token: CancelToken | None = None,
    ) -> PipelineResult:
        """Reconstruct a structured document directly from ordered document photos."""
        store, manifest, _keyframes = self._prepare_image_sequence_job(
            inputs,
            job_id=job_id,
            mode=mode,
            sort_mode=sort_mode,
            recursive=recursive,
            work_dir=work_dir,
            dedup_burst=dedup_burst,
            dewarp=dewarp,
            cancel_token=cancel_token,
        )
        return self._continue(
            store,
            manifest,
            Path(manifest.video_meta.path),
            output_dir=output_dir,
            photo_enhance=photo_enhance,
            cancel_token=cancel_token,
        )

    def scan_images(
        self,
        inputs: Sequence[Path],
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.PAGE_FLIP,
        sort_mode: ImageSortMode = "auto",
        recursive: bool = False,
        work_dir: Path | None = None,
        dedup_burst: bool | None = None,
        dewarp: str | None = None,
        final_status: JobStatus = JobStatus.PAUSED,
        cancel_token: CancelToken | None = None,
    ) -> ScanResult:
        """Ingest ordered photos offline and write ``batches_plan.json`` (no VLM calls)."""
        store, manifest, keyframes = self._prepare_image_sequence_job(
            inputs,
            job_id=job_id,
            mode=mode,
            sort_mode=sort_mode,
            recursive=recursive,
            work_dir=work_dir,
            dedup_burst=dedup_burst,
            dewarp=dewarp,
            cancel_token=cancel_token,
        )
        try:
            raise_if_cancelled(cancel_token)
            detected_mode = manifest.detected_mode
            batch_size = (
                self.config.recognition.batch_size_scroll
                if detected_mode == MotionMode.SCROLL
                else self.config.recognition.batch_size_page
            )
            planned = plan_batches(keyframes, batch_size=batch_size)
            payload = {
                "job_id": manifest.job_id,
                "source_video": manifest.video_meta.path,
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
        except JobCancelledError as exc:
            store.update_manifest(
                status=(
                    JobStatus.PAUSED
                    if exc.reason == "paused"
                    else JobStatus.CANCELLED
                ),
                error_message=str(exc)[:2000],
            )
            raise
        except Exception as exc:
            store.update_manifest(
                status=JobStatus.FAILED,
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise

        self._progress(
            f"Image scan complete: {len(keyframes)} image(s) -> "
            f"{len(planned)} batches ({plan_path})"
        )
        return ScanResult(
            job_id=manifest.job_id,
            work_dir=store.work_dir,
            manifest=manifest,
            keyframes=keyframes,
            plan_path=plan_path,
        )

    def import_batches(
        self,
        batches_source: Path,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        run_stitch_export: bool = True,
        photo_enhance: str | None = None,
    ) -> PipelineResult | list[BatchRecognitionResult]:
        """Import externally recognized batches, then stitch/export offline."""
        source = Path(batches_source)
        store = JobStore(self._resolve_work_dir(job_id, work_dir))
        manifest = store.load_manifest()
        if manifest is None:
            raise PipelineError(f"No job manifest found in {store.work_dir}; run scan first")
        keyframes = store.load_keyframes()
        if not keyframes:
            raise PipelineError(
                f"No keyframes found in {store.work_dir}; run scan/extract first"
            )

        batches = self._validate_batches(
            self._load_batches(source), {record.frame_id for record in keyframes}
        )

        try:
            # Invalidate any COMPLETED manifest before touching the batch cache so a
            # crash or stitch failure can never advertise a stale merged document.
            refreshed = store.update_manifest(
                current_stage=StageName.RECOGNIZE,
                status=JobStatus.RUNNING,
                error_message=None,
            )
            if refreshed is not None:
                manifest = refreshed

            store.delete_batches_from_index(0)
            for batch in batches:
                store.save_batch(batch)
            refreshed = store.update_manifest(
                current_stage=StageName.RECOGNIZE,
                status=JobStatus.RUNNING,
                total_batches=len(batches),
                completed_batches=len(batches),
                error_message=None,
            )
            if refreshed is not None:
                manifest = refreshed

            if not run_stitch_export:
                refreshed = store.update_manifest(
                    current_stage=StageName.RECOGNIZE,
                    status=JobStatus.PAUSED,
                    total_batches=len(batches),
                    completed_batches=len(batches),
                )
                if refreshed is not None:
                    manifest = refreshed
                self._progress(f"Imported {len(batches)} batches; stitch/export skipped")
                return batches

            self._progress("Stage 4: stitching imported batches")
            try:
                # Imported batches are stitched offline: never construct a network arbiter.
                stitcher = self._build_stitcher(allow_llm_arbiter=False)
                stitch_kwargs: dict[str, Any] = {
                    "job_id": manifest.job_id,
                    "source_video": manifest.video_meta.path,
                    "detected_mode": manifest.detected_mode,
                    "keyframes_by_id": {
                        record.frame_id: record for record in keyframes
                    },
                    "assets_dir": store.assets_dir,
                    "diagram_mode": self.config.export.diagram_mode,
                }
                if _accepts_keyword(stitcher.stitch, "photo_enhance"):
                    stitch_kwargs["photo_enhance"] = (
                        photo_enhance
                        if photo_enhance is not None
                        else self.config.ingest.photo_enhance
                    )
                stitched = stitcher.stitch(batches, **stitch_kwargs)
            finally:
                if self._active_arbiter is not None:
                    self._active_arbiter.close()
                    self._active_arbiter = None
            decisions: list[Any] = []
            if isinstance(stitched, tuple):
                document, decisions = stitched
            else:
                document = stitched
            store.save_merged_document(document)
            self._write_stitch_decisions(store, decisions)
            refreshed = store.update_manifest(current_stage=StageName.STITCH)
            if refreshed is not None:
                manifest = refreshed

            self._progress("Stage 5: exporting Markdown/Word/JSON")
            target = (
                Path(output_dir) if output_dir is not None else store.work_dir / "output"
            )
            export_result = export_document(
                document,
                target,
                self.config.export,
                source_assets_dir=store.assets_dir,
            )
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
        except Exception as exc:
            store.update_manifest(
                status=JobStatus.FAILED,
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise

        self._progress(f"Done: {len(document.blocks)} blocks -> {target}")
        return PipelineResult(
            job_id=manifest.job_id,
            work_dir=store.work_dir,
            manifest=manifest,
            keyframes=keyframes,
            batches=batches,
            document=document,
            export_result=export_result,
        )

    def resume(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        video_path: Path | None = None,
        output_dir: Path | None = None,
    ) -> PipelineResult:
        store = JobStore(self._resolve_work_dir(job_id, work_dir))
        manifest = store.load_manifest()
        if manifest is None:
            raise PipelineError(f"No job manifest found in {store.work_dir}")
        if manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC:
            if video_path is not None:
                raise PipelineError(
                    "Cannot pass --video when resuming an image_sequence job"
                )
            self._validate_image_sequence_ready(store, manifest)
            manifest = manifest.model_copy(
                update={
                    "status": JobStatus.RUNNING,
                    "error_message": None,
                    "updated_at": utc_now_iso(),
                }
            )
            store.save_manifest(manifest)
            return self._continue(
                store,
                manifest,
                Path(manifest.video_meta.path),
                output_dir=output_dir,
            )
        path = Path(video_path) if video_path is not None else Path(manifest.video_meta.path)
        if not path.is_file():
            raise FileNotFoundError(f"Source video not found for resume: {path}")
        meta = probe_video(path)
        previous_sha = manifest.video_meta.sha256_head
        if previous_sha and meta.sha256_head and previous_sha != meta.sha256_head:
            raise PipelineError(
                "Source video fingerprint changed since this job started; refusing to resume"
            )
        manifest = manifest.model_copy(
            update={
                "video_meta": meta,
                "status": JobStatus.RUNNING,
                "error_message": None,
                "updated_at": utc_now_iso(),
            }
        )
        store.save_manifest(manifest)
        return self._continue(store, manifest, path, output_dir=output_dir)

    def re_export(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        options: ExportOptions | None = None,
        photo_enhance: str | None = None,
    ) -> ExportResult:
        store = JobStore(self._resolve_work_dir(job_id, work_dir))
        manifest = store.load_manifest()
        if (
            manifest is not None
            and manifest.current_stage
            not in {StageName.STITCH, StageName.EXPORT, StageName.DONE}
        ):
            raise PipelineError(
                f"Merged document in {store.work_dir} is stale for stage "
                f"{manifest.current_stage}; run resume or import-batches without "
                "--no-export first"
            )
        document = store.load_merged_document()
        if document is None:
            raise PipelineError(
                f"No merged document found in {store.work_dir}; run extract/resume first"
            )
        export_options = options if options is not None else self.config.export
        effective_enhance = (
            photo_enhance
            if photo_enhance is not None
            else getattr(export_options, "photo_enhance", None)
        )
        explicit_enhance = photo_enhance is not None or (
            options is not None
            and getattr(options, "photo_enhance", None) is not None
        )
        target = Path(output_dir) if output_dir is not None else store.work_dir / "output"
        if explicit_enhance:
            keyframes = store.load_keyframes()
            if keyframes:
                mode = EnhanceMode(effective_enhance or photo_enhance)
                # Stage assets outside the job dir so neither keyframes/ nor assets/
                # is mutated while re-cropping figures for this export.
                with tempfile.TemporaryDirectory(
                    prefix="vs-enhanced-assets-",
                    ignore_cleanup_errors=True,
                ) as staging_tmp:
                    staging = Path(staging_tmp)
                    if store.assets_dir.is_dir():
                        shutil.copytree(
                            store.assets_dir, staging, dirs_exist_ok=True
                        )
                    self._recrop_figures_for_export(
                        document, keyframes, store.work_dir, staging, mode
                    )
                    return export_document(
                        document,
                        target,
                        export_options,
                        source_assets_dir=staging,
                    )
        return export_document(
            document,
            target,
            export_options,
            source_assets_dir=store.assets_dir,
        )

    @staticmethod
    def _recrop_figures_for_export(
        document: MergedDocument,
        keyframes: list[KeyframeRecord],
        work_dir: Path,
        staging_dir: Path,
        mode: EnhanceMode,
    ) -> int:
        """Re-crop valid figure blocks from pristine keyframes into ``staging_dir``.

        Returns the number of figures re-cropped.  Hostile or missing paths are
        skipped silently so a normal ``re_export`` never crashes; nothing outside
        ``staging_dir`` is ever written and ``work_dir/keyframes`` is read-only.
        """
        work = Path(work_dir).resolve()
        keyframes_dir = (work / "keyframes").resolve()
        selected_frames_dir = (work / "selected_frames").resolve()
        assets_root = (work / "assets").resolve()
        staging_root = Path(staging_dir).resolve()
        by_id = {record.frame_id: record for record in keyframes}
        recropped = 0
        for block in document.blocks:
            if (
                block.block_type != BlockType.FIGURE
                or block.figure_bbox is None
                or not block.figure_asset_path
            ):
                continue
            relative = Path(str(block.figure_asset_path).replace("\\", "/"))
            if relative.is_absolute() or relative.parts != ("assets", relative.name):
                continue
            name = relative.name
            if name in {"", ".", ".."} or "/" in name or "\\" in name:
                continue
            try:
                if not (assets_root / name).resolve().is_relative_to(assets_root):
                    continue
                destination = (staging_root / name).resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if not destination.is_relative_to(staging_root):
                continue
            frame_id = block.figure_frame_id
            if not frame_id and block.provenance and block.provenance.frame_ids:
                frame_id = block.provenance.frame_ids[0]
            record = by_id.get(frame_id) if frame_id else None
            if record is None:
                continue
            image_path = record.image_path
            if not image_path or "\x00" in image_path:
                continue
            try:
                source = Path(image_path).resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if not source.is_file() or not (
                source.is_relative_to(keyframes_dir)
                or source.is_relative_to(selected_frames_dir)
            ):
                continue
            bbox = block.figure_bbox
            try:
                with Image.open(source) as opened:
                    image = opened.convert("RGB")
                    width, height = image.size
                    left = max(0, min(width - 1, int(round(bbox.x1 * width))))
                    top = max(0, min(height - 1, int(round(bbox.y1 * height))))
                    right = max(left + 1, min(width, int(round(bbox.x2 * width))))
                    bottom = max(top + 1, min(height, int(round(bbox.y2 * height))))
                    cropped = image.crop((left, top, right, bottom))
            except (OSError, ValueError):
                continue
            cropped, _ = enhance_pil_image(cropped, mode=mode)
            destination.parent.mkdir(parents=True, exist_ok=True)
            cropped.save(destination, format="PNG")
            recropped += 1
        return recropped

    def generate_report(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        embed_keyframes: bool = False,
        report_filename: str = "inspection_report.html",
        locale: str = "zh",
    ) -> ReportArtifact:
        """Render the offline interactive inspection report for a stored job."""
        store = JobStore(self._resolve_work_dir(job_id, work_dir))
        manifest = store.load_manifest()
        if (
            manifest is not None
            and manifest.current_stage
            not in {StageName.STITCH, StageName.EXPORT, StageName.DONE}
        ):
            raise PipelineError(
                f"Merged document in {store.work_dir} is stale for stage "
                f"{manifest.current_stage}; run resume or import-batches without "
                "--no-export first"
            )
        document = store.load_merged_document()
        if document is None:
            raise PipelineError(
                f"No merged document found in {store.work_dir}; run extract/resume first"
            )
        keyframes = store.load_keyframes()
        decisions: list[StitchDecision] = []
        decisions_path = store.work_dir / "stitch_decisions.json"
        if decisions_path.is_file():
            try:
                raw = json.loads(decisions_path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise PipelineError(
                    f"Could not read stitch decisions from {decisions_path}: {exc}"
                ) from exc
            entries = raw.get("decisions") if isinstance(raw, dict) else raw
            if isinstance(entries, list):
                for entry in entries:
                    try:
                        decisions.append(StitchDecision.model_validate(entry))
                    except ValidationError:
                        continue
        history = None
        history_warning: str | None = None
        try:
            history = load_revision_history(store.work_dir)
        except RevisionError as exc:
            history_warning = f"Ignoring unreadable revision history: {exc}"
        target = Path(output_dir) if output_dir is not None else store.work_dir / "output"
        artifact = export_inspection_report(
            document,
            target,
            manifest=manifest,
            keyframes=keyframes,
            stitch_decisions=decisions,
            source_assets_dir=store.assets_dir,
            embed_keyframes=embed_keyframes,
            report_filename=report_filename,
            locale=locale,
            revision_history=history,
        )
        if history_warning is not None:
            artifact.warnings.append(history_warning)
        return artifact

    def resolve_report_serve_target(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
    ) -> tuple[Path, str]:
        """Resolve an existing job dir and authoritative ``job_id`` for ``report --serve``."""
        resolved_work_dir = self._resolve_existing_job_dir(job_id, work_dir)
        store = JobStore(resolved_work_dir)
        document = self._require_merged_document(store)
        return resolved_work_dir, document.job_id

    def _resolve_review_input(
        self,
        review_path: str | Path | None,
        job_id: str | None,
        work_dir: Path | None,
    ) -> tuple[Path, Path | None]:
        """Resolve explicit ``review_path`` or auto-discover ``<work_dir>/review.json``."""
        if review_path is not None:
            return Path(review_path), None
        if job_id is None and work_dir is None:
            raise PipelineError(
                "Provide --review, or a job id / --work-dir containing review.json"
            )
        target = self._resolve_existing_job_dir(job_id, work_dir)
        candidate = default_review_path(target)
        if not candidate.is_file():
            raise PipelineError(
                f"No review file found at {candidate}; pass --review or annotate "
                "via 'video-scribe report --serve'"
            )
        return candidate, target

    def plan_revision(
        self,
        review_path: str | Path | None = None,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        plan_output_path: Path | None = None,
    ) -> RevisionPlan:
        """Build (and persist) the zero-VLM revision plan for a review file."""
        resolved_review, pre_resolved_target = self._resolve_review_input(
            review_path, job_id, work_dir
        )
        review = load_review_document(resolved_review)
        target = (
            pre_resolved_target
            if pre_resolved_target is not None
            else self._resolve_existing_job_dir(
                job_id,
                work_dir,
                inferred_job_id=(
                    review.job_id if job_id is None and work_dir is None else None
                ),
            )
        )
        store = JobStore(target)
        manifest = self._require_revisable_stage(store.load_manifest(), target)
        document = self._require_merged_document(store)
        plan = build_revision_plan(
            job_id=manifest.job_id,
            work_dir=store.work_dir,
            review_path=str(resolved_review),
            document=document,
            review=review,
            keyframes=store.load_keyframes(),
        )
        output = (
            Path(plan_output_path)
            if plan_output_path is not None
            else store.work_dir / "revision_plan.json"
        )
        _write_json_atomic(output, plan.model_dump(mode="json", by_alias=True))
        return plan

    def apply_revision_patch(
        self,
        patch_source: RevisionPatch | dict[str, Any] | str | Path,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        review_path: str | Path | None = None,
        export_options: ExportOptions | None = None,
        run_export: bool = True,
        generate_report: bool = True,
        report_locale: str = "zh",
        embed_keyframes: bool = False,
        photo_enhance: str | None = None,
    ) -> RevisionApplyResult:
        """Apply an offline patch atomically, then cascade export + report."""
        patch = load_revision_patch(patch_source)
        review = (
            load_review_document(review_path) if review_path is not None else None
        )
        inferred = patch.job_id
        if inferred is None and review is not None:
            inferred = review.job_id
        target = self._resolve_existing_job_dir(
            job_id,
            work_dir,
            inferred_job_id=(
                inferred if job_id is None and work_dir is None else None
            ),
        )
        store = JobStore(target)
        manifest = self._require_revisable_stage(store.load_manifest(), target)
        document = self._require_merged_document(store)
        if patch.job_id is not None and patch.job_id != manifest.job_id:
            raise RevisionError(
                f"Patch job_id {patch.job_id!r} does not match job "
                f"{manifest.job_id!r}"
            )
        audit_path = patch.review_path
        if review is not None:
            if review.job_id != manifest.job_id:
                raise RevisionError(
                    f"Review job_id {review.job_id!r} does not match job "
                    f"{manifest.job_id!r}"
                )
            audit_path = str(Path(review_path))
            notes = {
                item.block_id: item.note
                for item in extract_actionable_items(review)
                if item.note.strip()
            }
            if notes:
                edits = [
                    edit.model_copy(update={"review_note": notes[edit.block_id]})
                    if not edit.review_note.strip() and edit.block_id in notes
                    else edit
                    for edit in patch.edits
                ]
                patch = patch.model_copy(update={"edits": edits})
        return self._apply_patch_and_cascade(
            patch=patch,
            store=store,
            manifest=manifest,
            document=document,
            keyframes=store.load_keyframes(),
            source="patch",
            review_path=audit_path,
            output_dir=output_dir,
            export_options=export_options,
            run_export=run_export,
            generate_report=generate_report,
            report_locale=report_locale,
            embed_keyframes=embed_keyframes,
            photo_enhance=photo_enhance,
        )

    def revise_with_vlm(
        self,
        review_path: str | Path | None = None,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        reviser: BlockReviserFn | None = None,
        export_options: ExportOptions | None = None,
        run_export: bool = True,
        generate_report: bool = True,
        report_locale: str = "zh",
        embed_keyframes: bool = False,
        photo_enhance: str | None = None,
    ) -> RevisionApplyResult:
        """Revise actionable blocks through a VLM plug, caching every result."""
        resolved_review, pre_resolved_target = self._resolve_review_input(
            review_path, job_id, work_dir
        )
        review = load_review_document(resolved_review)
        target = (
            pre_resolved_target
            if pre_resolved_target is not None
            else self._resolve_existing_job_dir(
                job_id,
                work_dir,
                inferred_job_id=(
                    review.job_id if job_id is None and work_dir is None else None
                ),
            )
        )
        store = JobStore(target)
        manifest = self._require_revisable_stage(store.load_manifest(), target)
        if review.job_id != manifest.job_id:
            raise RevisionError(
                f"Review job_id {review.job_id!r} does not match job "
                f"{manifest.job_id!r}"
            )
        document = self._require_merged_document(store)
        actionable = extract_actionable_items(review)
        known = {block.block_id for block in document.blocks}
        missing = [item.block_id for item in actionable if item.block_id not in known]
        if missing:
            raise RevisionError(
                "Review references unknown block ids: " + ", ".join(missing)
            )
        if not actionable:
            return RevisionApplyResult(
                job_id=manifest.job_id,
                work_dir=store.work_dir,
                revision_id=None,
                source="noop",
                applied_block_ids=[],
                deleted_block_ids=[],
                recropped_block_ids=[],
                cached_block_ids=[],
                warnings=[],
                document=document,
                history_path=None,
                export_result=None,
                report_artifact=None,
            )
        keyframes = store.load_keyframes()
        plan = build_revision_plan(
            job_id=manifest.job_id,
            work_dir=store.work_dir,
            review_path=str(resolved_review),
            document=document,
            review=review,
            keyframes=keyframes,
        )
        active = reviser
        owned = reviser is None
        if active is None:
            effective = self._effective_recognition_config()
            if effective.provider == "sidecar":
                raise RevisionError(
                    "provider='sidecar' is a pure-offline OCR/layout backend and does not "
                    "support --vlm chat revision; use --apply-patch or switch to an "
                    "OpenAI-compatible / Ollama VLM provider."
                )
            if not recognition_is_configured(effective):
                raise RecognitionNotConfiguredError(
                    "No VLM API key configured for --vlm; set "
                    "VIDEO_SCRIBE_VLM_API_KEY or recognition.api_key"
                )
            active = OpenAIBlockReviser(effective)
        model_name = str(
            getattr(active, "model_name", "")
            or getattr(active, "__name__", "custom")
        )
        cache = RevisionCache(store.work_dir, job_id=manifest.job_id)
        edits: list[BlockPatch] = []
        cached_ids: list[str] = []
        try:
            for item in plan.targets:
                key = cache_key(
                    job_id=manifest.job_id,
                    block_id=item.block_id,
                    status=item.status,
                    review_note=item.note,
                    model_name=model_name,
                    current_block=item.current_block,
                    frame_ids=item.frame_ids,
                )
                cached = cache.get(key)
                if cached is not None:
                    if cached.block_id != item.block_id:
                        raise RevisionError(
                            f"Revision cache entry for {item.block_id!r} refers to "
                            f"{cached.block_id!r}"
                        )
                    edits.append(cached)
                    cached_ids.append(item.block_id)
                    continue
                request = RevisionRequest(
                    job_id=manifest.job_id,
                    block_id=item.block_id,
                    status=item.status,
                    review_note=item.note,
                    block=DocumentBlock.model_validate(item.current_block),
                    keyframe_paths=[Path(path) for path in item.keyframe_paths],
                    context_before=(
                        item.context_before.excerpt if item.context_before else ""
                    ),
                    context_after=(
                        item.context_after.excerpt if item.context_after else ""
                    ),
                    model_name=model_name,
                )
                produced = BlockPatch.model_validate(active(request))
                if produced.block_id != item.block_id:
                    raise RevisionError(
                        f"Reviser returned a patch for {produced.block_id!r}, "
                        f"expected {item.block_id!r}"
                    )
                produced = produced.model_copy(
                    update={"review_note": produced.review_note or item.note}
                )
                dry_run_patch = RevisionPatch(
                    schema=REVISION_PATCH_SCHEMA,
                    job_id=manifest.job_id,
                    edits=[produced],
                )
                apply_patch_to_document(
                    document,
                    dry_run_patch,
                    work_dir=store.work_dir,
                    keyframes=keyframes,
                    dry_run=True,
                    photo_enhance=(
                        photo_enhance
                        if photo_enhance is not None
                        else self.config.ingest.photo_enhance
                    ),
                )
                cache.put(key, produced)
                edits.append(produced)
        finally:
            if owned:
                close = getattr(active, "close", None)
                if callable(close):
                    close()
        patch = RevisionPatch(
            schema=REVISION_PATCH_SCHEMA,
            job_id=manifest.job_id,
            review_path=str(resolved_review),
            edits=edits,
        )
        result = self._apply_patch_and_cascade(
            patch=patch,
            store=store,
            manifest=manifest,
            document=document,
            keyframes=keyframes,
            source="vlm",
            review_path=str(resolved_review),
            output_dir=output_dir,
            export_options=export_options,
            run_export=run_export,
            generate_report=generate_report,
            report_locale=report_locale,
            embed_keyframes=embed_keyframes,
            cached_block_ids=cached_ids,
            photo_enhance=photo_enhance,
        )
        return result

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _load_batches(source: Path) -> list[BatchRecognitionResult]:
        if not source.exists():
            raise PipelineError(f"Batches source does not exist: {source}")
        if source.is_dir():
            files = sorted(path for path in source.glob("*.json") if path.is_file())
            if not files:
                raise PipelineError(f"No batch JSON files found in directory: {source}")
        else:
            files = [source]

        raw_entries: list[Any] = []
        for path in files:
            try:
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                raise PipelineError(f"Could not read batch file {path}: {exc}") from exc
            try:
                raw = json.loads(text)
            except json.JSONDecodeError as exc:
                raise PipelineError(f"Malformed JSON in batch file {path}: {exc}") from exc
            raw_entries.extend(_coerce_batch_entries(raw, path))

        batches: list[BatchRecognitionResult] = []
        for entry in raw_entries:
            try:
                batches.append(BatchRecognitionResult.model_validate(entry))
            except ValidationError as exc:
                raise PipelineError(f"Invalid batch payload: {exc}") from exc
        return batches

    @staticmethod
    def _validate_batches(
        batches: list[BatchRecognitionResult], keyframe_ids: set[str]
    ) -> list[BatchRecognitionResult]:
        if not batches:
            raise PipelineError("No batches to import")
        ordered = sorted(batches, key=lambda batch: batch.batch_index)
        indexes = [batch.batch_index for batch in ordered]
        if indexes != list(range(len(ordered))):
            raise PipelineError(
                f"Batch indexes must be contiguous 0..{len(ordered) - 1}; got {indexes}"
            )
        batch_ids = [batch.batch_id for batch in ordered]
        duplicates = sorted({batch_id for batch_id in batch_ids if batch_ids.count(batch_id) > 1})
        if duplicates:
            raise PipelineError(f"Duplicate batch_id values: {', '.join(duplicates)}")
        unknown = sorted(
            {
                frame_id
                for batch in ordered
                for frame_id in batch.frame_ids
                if frame_id not in keyframe_ids
            }
        )
        if unknown:
            raise PipelineError(
                "Batches reference unknown frame_ids: " + ", ".join(unknown[:20])
            )
        return ordered

    @staticmethod
    def _image_keyframes_intact(
        keyframes: Sequence[KeyframeRecord], work_dir: Path
    ) -> bool:
        if not keyframes:
            return False
        keyframes_root = (Path(work_dir) / "keyframes").resolve()
        for record in keyframes:
            if not record.image_path or "\x00" in record.image_path:
                return False
            try:
                resolved = Path(record.image_path).resolve()
            except (OSError, RuntimeError, ValueError):
                return False
            if not resolved.is_file() or not resolved.is_relative_to(keyframes_root):
                return False
        return True

    def _validate_image_sequence_ready(
        self, store: JobStore, manifest: JobManifest
    ) -> list[KeyframeRecord]:
        keyframes = store.load_keyframes()
        if (
            manifest.current_stage in _PRE_EXTRACT_STAGES
            or manifest.total_keyframes <= 0
            or len(keyframes) != manifest.total_keyframes
            or not self._image_keyframes_intact(keyframes, store.work_dir)
        ):
            raise PipelineError(
                f"Image-sequence keyframes in {store.work_dir} are incomplete or "
                "missing; re-run `video-scribe extract-images` or `scan-images`"
            )
        return keyframes

    def _needs_scan(self, manifest: JobManifest, keyframes: list[KeyframeRecord]) -> bool:
        if manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC:
            return False
        plans = plan_segments(
            manifest.video_meta.duration_sec,
            segment_duration_sec=self.config.ingest.segment_duration_sec,
            segment_overlap_sec=self.config.ingest.segment_overlap_sec,
        )
        final_segment = plans[-1].index if plans else -1
        return (
            not keyframes
            or manifest.current_stage in _PRE_EXTRACT_STAGES
            or manifest.last_completed_segment < final_segment
        )

    def _ensure_keyframes(
        self,
        store: JobStore,
        manifest: JobManifest,
        video_path: Path,
        *,
        cancel_token: CancelToken | None = None,
    ) -> tuple[list[KeyframeRecord], JobManifest]:
        if manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC:
            return self._validate_image_sequence_ready(store, manifest), manifest
        keyframes = store.load_keyframes()
        if self._needs_scan(manifest, keyframes):
            self._progress("Stage 1-2: probing / scanning keyframes")
            store.set_stage(StageName.SCAN, status=JobStatus.RUNNING)
            outcome: ExtractionOutcome = extract_keyframes(
                video_path,
                store.work_dir,
                store,
                config=self.config.ingest,
                meta=manifest.video_meta,
                roi=manifest.roi,
                requested_mode=manifest.requested_mode,
                detector_factory=self.detector_factory,
                roi_detector=self.roi_detector,
                progress=self._progress,
                cancel_token=cancel_token,
            )
            keyframes = outcome.keyframes
            refreshed = store.update_manifest(
                current_stage=StageName.EXTRACT_FRAMES,
                detected_mode=outcome.detected_mode,
                total_keyframes=len(keyframes),
                roi=outcome.roi,
            )
            if refreshed is not None:
                manifest = refreshed
        if not keyframes:
            raise PipelineError("No keyframes were extracted; nothing to recognize")
        return keyframes, manifest

    def _resolve_work_dir(self, job_id: str | None, work_dir: Path | None) -> Path:
        if work_dir is not None:
            return Path(work_dir)
        if job_id is None:
            raise PipelineError("Provide a job id (positional) or an explicit --work-dir")
        return self.work_root / job_id

    def _resolve_existing_job_dir(
        self,
        job_id: str | None,
        work_dir: Path | None,
        inferred_job_id: str | None = None,
    ) -> Path:
        """Resolve a revision target without ever creating a stray job dir."""
        work_root = Path(self.work_root).resolve()
        contained = False
        if job_id is not None:
            candidate = work_root / _plain_job_dir_name(job_id)
            contained = True
        elif work_dir is not None:
            candidate = Path(work_dir)
        elif inferred_job_id is not None:
            candidate = work_root / _plain_job_dir_name(inferred_job_id)
            contained = True
        else:
            raise PipelineError(
                "Provide a job id (positional), an explicit --work-dir, or a "
                "--review/--apply-patch file that names its job"
            )
        resolved = candidate.resolve()
        if contained and not resolved.is_relative_to(work_root):
            raise PipelineError(
                f"Job directory {resolved} escapes the work root {work_root}"
            )
        if not resolved.is_dir():
            raise PipelineError(
                f"Job directory does not exist: {resolved}; run extract first"
            )
        if not (resolved / "state.db").is_file():
            raise PipelineError(
                f"Not a video-scribe job directory (missing state.db): {resolved}"
            )
        return resolved

    @staticmethod
    def _require_revisable_stage(
        manifest: JobManifest | None, work_dir: Path
    ) -> JobManifest:
        if manifest is None:
            raise PipelineError(f"No job manifest found in {work_dir}")
        if manifest.current_stage not in _REVISABLE_STAGES:
            raise PipelineError(
                f"Cannot revise job at stage {manifest.current_stage}; finish "
                "extract/resume until stitch, export, or done"
            )
        return manifest

    @staticmethod
    def _require_merged_document(store: JobStore) -> MergedDocument:
        document = store.load_merged_document()
        if document is None:
            raise PipelineError(
                f"No merged document found in {store.work_dir}; run extract/resume first"
            )
        return document

    def _apply_patch_and_cascade(
        self,
        *,
        patch: RevisionPatch,
        store: JobStore,
        manifest: JobManifest,
        document: MergedDocument,
        keyframes: list[KeyframeRecord],
        source: Literal["patch", "vlm"],
        review_path: str | None,
        output_dir: Path | None,
        export_options: ExportOptions | None,
        run_export: bool,
        generate_report: bool,
        report_locale: str,
        embed_keyframes: bool,
        cached_block_ids: list[str] | None = None,
        photo_enhance: str | None = None,
    ) -> RevisionApplyResult:
        history = load_revision_history(store.work_dir)
        if history is not None and history.job_id != document.job_id:
            raise RevisionError(
                f"Revision history belongs to job {history.job_id!r}, "
                f"not {document.job_id!r}"
            )
        outcome = apply_patch_to_document(
            document,
            patch,
            work_dir=store.work_dir,
            keyframes=keyframes,
            photo_enhance=(
                photo_enhance
                if photo_enhance is not None
                else self.config.ingest.photo_enhance
            ),
        )
        store.save_merged_document(outcome.document)
        entries = [
            RevisionHistoryEntry(
                block_id=edit.block_id,
                action=edit.action,
                changed_fields=list(
                    outcome.changed_fields.get(edit.block_id, [])
                ),
                reason=edit.reason,
                review_note=edit.review_note,
            )
            for edit in patch.edits
        ]
        history = record_revision(
            history,
            job_id=manifest.job_id,
            source=source,
            review_path=review_path,
            entries=entries,
            before_snapshots=outcome.before_snapshots,
            after_snapshots=outcome.after_snapshots,
        )
        history_path = save_revision_history(store.work_dir, history)
        export_result: ExportResult | None = None
        if run_export:
            target = (
                Path(output_dir)
                if output_dir is not None
                else store.work_dir / "output"
            )
            export_result = export_document(
                outcome.document,
                target,
                export_options if export_options is not None else self.config.export,
                source_assets_dir=store.assets_dir,
            )
        report_artifact: ReportArtifact | None = None
        if generate_report:
            report_artifact = self.generate_report(
                manifest.job_id,
                work_dir=store.work_dir,
                output_dir=output_dir,
                embed_keyframes=embed_keyframes,
                locale=report_locale,
            )
        return RevisionApplyResult(
            job_id=manifest.job_id,
            work_dir=store.work_dir,
            revision_id=history.revisions[-1].revision_id,
            source=source,
            applied_block_ids=list(outcome.applied_block_ids),
            deleted_block_ids=list(outcome.deleted_block_ids),
            recropped_block_ids=list(outcome.recropped_block_ids),
            cached_block_ids=list(cached_block_ids or []),
            warnings=list(outcome.warnings),
            document=outcome.document,
            history_path=history_path,
            export_result=export_result,
            report_artifact=report_artifact,
        )

    def batch_extract(
        self,
        input_dir: Path,
        *,
        collection_id: str | None = None,
        title: str | None = None,
        recursive: bool = False,
        mode: MotionMode = MotionMode.AUTO,
        sort_mode: ImageSortMode = "auto",
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        export_options: ExportOptions | None = None,
        photo_enhance: str | None = None,
        dedup_burst: bool | None = None,
        dewarp: str | None = None,
        subtitles: str = "off",
        asr_model: str | None = None,
        asr_base_url: str | None = None,
        asr_api_key: str | None = None,
        asr_language: str | None = None,
        asr_force: bool = False,
        include_toc: bool = True,
        generate_report: bool = True,
        report_locale: str = "zh",
        continue_on_error: bool = False,
        transcriber_fn: AudioTranscriberFn | None = None,
        cancel_token: CancelToken | None = None,
    ) -> BatchCollectionResult:
        """Extract a mixed directory of videos and photo folders into one unified document."""
        return run_batch_collection(
            self,
            input_dir,
            collection_id=collection_id,
            title=title,
            recursive=recursive,
            mode=mode,
            sort_mode=sort_mode,
            work_dir=work_dir,
            output_dir=output_dir,
            export_options=export_options,
            photo_enhance=photo_enhance,
            dedup_burst=dedup_burst,
            dewarp=dewarp,
            subtitles=subtitles,
            asr_model=asr_model,
            asr_base_url=asr_base_url,
            asr_api_key=asr_api_key,
            asr_language=asr_language,
            asr_force=asr_force,
            include_toc=include_toc,
            generate_report=generate_report,
            report_locale=report_locale,
            continue_on_error=continue_on_error,
            transcriber_fn=transcriber_fn,
            progress=self._progress,
            cancel_token=cancel_token,
        )

    def _effective_recognition_config(self) -> RecognitionConfig:
        """Recognition config with env fallbacks applied (shared with the stitcher)."""
        config = self.config.recognition
        base_url = (
            config.base_url
            or os.environ.get("VIDEO_SCRIBE_VLM_BASE_URL", "")
            or os.environ.get("OPENAI_BASE_URL", "")
        ).strip()
        api_key = (
            config.api_key or os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", "")
        ).strip()
        if (
            not api_key
            and config.provider != "sidecar"
            and not is_local_endpoint(base_url)
        ):
            api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        return config.model_copy(update={"api_key": api_key, "base_url": base_url})

    def _build_recognizer(self) -> RecognizerBackend:
        effective = self._effective_recognition_config()
        if not recognition_is_configured(effective):
            raise RecognitionNotConfiguredError(
                "No VLM API key configured; set VIDEO_SCRIBE_VLM_API_KEY in the environment "
                "or recognition.api_key in YAML"
            )
        if effective.provider == "sidecar":
            return SidecarRecognizer(effective)
        return OpenAIVLMRecognizer(effective)

    def _build_stitcher(
        self,
        *,
        allow_llm_arbiter: bool = True,
        cancel_token: CancelToken | None = None,
    ) -> Any:
        arbiter = None
        if allow_llm_arbiter and self.config.stitching.enable_llm_arbiter:
            effective = self._effective_recognition_config()
            if effective.provider != "sidecar" and recognition_is_configured(effective):
                arbiter = SyncOpenAIBoundaryArbiter(
                    effective, cancel_token=cancel_token
                )
                self._active_arbiter = arbiter
        if self.stitcher_factory is not None:
            return self.stitcher_factory(self.config.stitching, arbiter_fn=arbiter)
        try:
            from video_scribe.stitching.pipeline import DocumentStitcher
        except ImportError as exc:
            raise PipelineError(
                "Stitching module (Track A) is not available; cannot merge batches yet"
            ) from exc
        return DocumentStitcher(self.config.stitching, arbiter_fn=arbiter)

    def _write_stitch_decisions(self, store: JobStore, decisions: list[Any]) -> None:
        serialized = [
            decision.model_dump(mode="json")
            if hasattr(decision, "model_dump")
            else decision
            for decision in decisions
        ]
        _write_json_atomic(store.work_dir / "stitch_decisions.json", serialized)

    def _continue(
        self,
        store: JobStore,
        manifest: JobManifest,
        video_path: Path,
        *,
        output_dir: Path | None,
        photo_enhance: str | None = None,
        cancel_token: CancelToken | None = None,
    ) -> PipelineResult:
        enhance_mode = (
            photo_enhance
            if photo_enhance is not None
            else self.config.ingest.photo_enhance
        )
        try:
            keyframes, manifest = self._ensure_keyframes(
                store, manifest, video_path, cancel_token=cancel_token
            )
            raise_if_cancelled(cancel_token)

            self._progress("Stage 3: preparing keyframe batches")
            cached_batches = sorted(store.load_batches(), key=lambda batch: batch.batch_index)
            covered_frame_ids = [
                frame_id for batch in cached_batches for frame_id in batch.frame_ids
            ]
            expected_frame_ids = [record.frame_id for record in keyframes]
            fully_cached = (
                bool(cached_batches)
                and covered_frame_ids == expected_frame_ids
                and [batch.batch_index for batch in cached_batches]
                == list(range(len(cached_batches)))
            )
            if fully_cached:
                batches = cached_batches
                self._progress(f"Stage 3: reusing {len(batches)} cached batches (no VLM calls)")
            else:
                backend = (
                    self.recognizer if self.recognizer is not None else self._build_recognizer()
                )
                batcher = BatchRecognizer(
                    backend,
                    store,
                    self.config.recognition,
                    detected_mode=manifest.detected_mode,
                    progress=self._progress,
                    cancel_token=cancel_token,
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

            self._progress("Stage 4: stitching document blocks")
            raise_if_cancelled(cancel_token)
            document = store.load_merged_document()
            if document is not None:
                self._progress("Stage 4: reusing stored merged document")
            if document is None:
                try:
                    stitcher = self._build_stitcher(cancel_token=cancel_token)
                    stitch_kwargs: dict[str, Any] = {
                        "job_id": manifest.job_id,
                        "source_video": str(video_path),
                        "detected_mode": manifest.detected_mode,
                        "keyframes_by_id": {
                            record.frame_id: record for record in keyframes
                        },
                        "assets_dir": store.assets_dir,
                        "diagram_mode": self.config.export.diagram_mode,
                    }
                    if _accepts_keyword(stitcher.stitch, "photo_enhance"):
                        stitch_kwargs["photo_enhance"] = enhance_mode
                    stitched = stitcher.stitch(batches, **stitch_kwargs)
                finally:
                    if self._active_arbiter is not None:
                        self._active_arbiter.close()
                        self._active_arbiter = None
                decisions: list[Any] = []
                if isinstance(stitched, tuple):
                    document, decisions = stitched
                else:
                    document = stitched
                store.save_merged_document(document)
                self._write_stitch_decisions(store, decisions)
                refreshed = store.update_manifest(current_stage=StageName.STITCH)
                if refreshed is not None:
                    manifest = refreshed

            self._progress("Stage 5: exporting Markdown/Word/JSON")
            raise_if_cancelled(cancel_token)
            target = (
                Path(output_dir) if output_dir is not None else store.work_dir / "output"
            )
            export_result = export_document(
                document,
                target,
                self.config.export,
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
            self._progress(f"Done: {len(document.blocks)} blocks -> {target}")
            return PipelineResult(
                job_id=manifest.job_id,
                work_dir=store.work_dir,
                manifest=manifest,
                keyframes=keyframes,
                batches=batches,
                document=document,
                export_result=export_result,
            )
        except JobCancelledError as exc:
            store.update_manifest(
                status=(
                    JobStatus.PAUSED if exc.reason == "paused" else JobStatus.CANCELLED
                ),
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise
        except Exception as exc:
            store.update_manifest(
                status=JobStatus.FAILED,
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise

    @staticmethod
    def _effective_keyframes_for_roi(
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

    @staticmethod
    def _record_export_artifacts(
        work_dir: Path,
        export_result: ExportResult,
        *,
        merge_existing: bool = False,
    ) -> None:
        status_path = work_dir / "export_artifacts.json"
        existing_by_fmt: dict[str, dict[str, Any]] = {}
        if merge_existing and status_path.is_file():
            try:
                raw = json.loads(status_path.read_text(encoding="utf-8"))
                for item in raw.get("artifacts", []):
                    if isinstance(item, dict) and item.get("fmt"):
                        existing_by_fmt[str(item["fmt"])] = item
            except (OSError, ValueError):
                pass
        for art in export_result.artifacts:
            fmt = art.format.value
            failed = art.engine == "failed" or not art.path
            existing_by_fmt[fmt] = {
                "fmt": fmt,
                "state": "failed" if failed else "ok",
                "bytes": int(art.size_bytes),
                "filename": Path(art.path).name if art.path else "",
                "reason": art.warnings[0] if failed and art.warnings else None,
            }
        _write_json_atomic(status_path, {"artifacts": list(existing_by_fmt.values())})

    def extract_from_scan(
        self,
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
        resolved_dir = self._resolve_existing_job_dir(job_id, work_dir)
        store = JobStore(resolved_dir)
        manifest = store.load_manifest()
        if manifest is None:
            raise PipelineError(f"No job manifest found in {store.work_dir}")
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
            raise SelectionValidationError(
                "Unknown frame_id(s): " + ", ".join(unknown[:20])
            )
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

        is_full = _is_full_roi(norm_roi)
        invalidate_batches = (
            (prev_recognized_roi is None and not is_full)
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

        refreshed = store.update_manifest(
            current_stage=StageName.RECOGNIZE,
            status=JobStatus.RUNNING,
            error_message=None,
        )
        if refreshed is not None:
            manifest = refreshed

        enhance_mode = (
            photo_enhance
            if photo_enhance is not None
            else self.config.ingest.photo_enhance
        )
        effective_export_opts = (
            export_options if export_options is not None else self.config.export
        )
        target = Path(output_dir) if output_dir is not None else store.work_dir / "output"

        try:
            effective_keyframes = self._effective_keyframes_for_roi(
                store, selected_keyframes, norm_roi
            )

            self._progress("Stage 3: preparing selected keyframe batches")
            cached_batches = sorted(
                store.load_batches(), key=lambda batch: batch.batch_index
            )
            covered_frame_ids = [
                frame_id for batch in cached_batches for frame_id in batch.frame_ids
            ]
            expected_frame_ids = [record.frame_id for record in effective_keyframes]
            fully_cached = (
                not invalidate_batches
                and bool(cached_batches)
                and covered_frame_ids == expected_frame_ids
                and [batch.batch_index for batch in cached_batches]
                == list(range(len(cached_batches)))
            )
            if fully_cached:
                batches = cached_batches
                self._progress(
                    f"Stage 3: reusing {len(batches)} cached batches (no VLM calls)"
                )
            else:
                backend = (
                    self.recognizer
                    if self.recognizer is not None
                    else self._build_recognizer()
                )
                batcher = BatchRecognizer(
                    backend,
                    store,
                    self.config.recognition,
                    detected_mode=manifest.detected_mode,
                    progress=self._progress,
                    cancel_token=cancel_token,
                )
                batches = batcher.run(effective_keyframes)
            raise_if_cancelled(cancel_token)
            refreshed = store.update_manifest(
                current_stage=StageName.RECOGNIZE,
                total_batches=len(batches),
                completed_batches=len(batches),
            )
            if refreshed is not None:
                manifest = refreshed

            self._progress("Stage 4: stitching selected document blocks")
            raise_if_cancelled(cancel_token)
            try:
                stitcher = self._build_stitcher(cancel_token=cancel_token)
                stitch_kwargs: dict[str, Any] = {
                    "job_id": manifest.job_id,
                    "source_video": manifest.video_meta.path,
                    "detected_mode": manifest.detected_mode,
                    "keyframes_by_id": {
                        record.frame_id: record for record in effective_keyframes
                    },
                    "assets_dir": store.assets_dir,
                    "diagram_mode": effective_export_opts.diagram_mode,
                }
                if _accepts_keyword(stitcher.stitch, "photo_enhance"):
                    stitch_kwargs["photo_enhance"] = enhance_mode
                stitched = stitcher.stitch(batches, **stitch_kwargs)
            finally:
                if self._active_arbiter is not None:
                    self._active_arbiter.close()
                    self._active_arbiter = None
            decisions: list[Any] = []
            if isinstance(stitched, tuple):
                document, decisions = stitched
            else:
                document = stitched
            store.save_merged_document(document)
            self._write_stitch_decisions(store, decisions)
            refreshed = store.update_manifest(current_stage=StageName.STITCH)
            if refreshed is not None:
                manifest = refreshed

            self._progress("Stage 5: exporting selected document formats")
            raise_if_cancelled(cancel_token)
            export_result = export_document(
                document,
                target,
                effective_export_opts,
                source_assets_dir=store.assets_dir,
                isolate_format_errors=isolate_format_errors,
                cancel_token=cancel_token,
            )
            self._record_export_artifacts(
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
                self.generate_report(
                    manifest.job_id,
                    work_dir=store.work_dir,
                    output_dir=target,
                    locale=report_lang,
                )

            self._progress(f"Done: {len(document.blocks)} blocks -> {target}")
            return PipelineResult(
                job_id=manifest.job_id,
                work_dir=store.work_dir,
                manifest=manifest,
                keyframes=effective_keyframes,
                batches=batches,
                document=document,
                export_result=export_result,
            )
        except JobCancelledError as exc:
            store.update_manifest(
                status=(
                    JobStatus.PAUSED if exc.reason == "paused" else JobStatus.CANCELLED
                ),
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise
        except Exception as exc:
            store.update_manifest(
                status=JobStatus.FAILED,
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise

    def reexport_job(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        export_options: ExportOptions | None = None,
        formats: Sequence[ExportFormat | str] | None = None,
        isolate_format_errors: bool = False,
        photo_enhance: str | None = None,
        cancel_token: CancelToken | None = None,
    ) -> ExportResult:
        """Export additional formats from persisted ``merged_document.json`` with zero VLM calls."""
        raise_if_cancelled(cancel_token)
        if work_dir is not None and not (Path(work_dir) / "state.db").is_file():
            resolved_dir = Path(work_dir).resolve()
            if not resolved_dir.is_dir():
                raise PipelineError(f"Job directory does not exist: {resolved_dir}")
            doc_path = resolved_dir / "merged_document.json"
            if not doc_path.is_file():
                raise PipelineError(f"No merged_document.json found in {resolved_dir}")
            document = MergedDocument.model_validate_json(
                doc_path.read_text(encoding="utf-8-sig")
            )
            assets_dir = resolved_dir / "assets"
            keyframes: list[KeyframeRecord] = []
        else:
            resolved_dir = self._resolve_existing_job_dir(job_id, work_dir)
            store = JobStore(resolved_dir)
            document = store.load_merged_document()
            if document is None:
                doc_path = resolved_dir / "merged_document.json"
                if doc_path.is_file():
                    document = MergedDocument.model_validate_json(
                        doc_path.read_text(encoding="utf-8-sig")
                    )
                else:
                    raise PipelineError(
                        f"No merged document found in {resolved_dir}; run extract/resume first"
                    )
            assets_dir = store.assets_dir
            keyframes = store.load_keyframes()

        base_opts = export_options if export_options is not None else self.config.export
        if formats is not None:
            parsed_formats = [
                fmt
                if isinstance(fmt, ExportFormat)
                else ExportFormat(str(fmt).strip().lower())
                for fmt in formats
            ]
            effective_opts = base_opts.model_copy(update={"formats": parsed_formats})
        else:
            effective_opts = base_opts

        target = Path(output_dir) if output_dir is not None else resolved_dir / "output"
        effective_enhance = (
            photo_enhance
            if photo_enhance is not None
            else getattr(effective_opts, "photo_enhance", None)
        )
        explicit_enhance = photo_enhance is not None or (
            export_options is not None
            and getattr(export_options, "photo_enhance", None) is not None
        )

        if explicit_enhance and keyframes:
            sel_path = resolved_dir / "frame_selection.json"
            if sel_path.is_file():
                try:
                    sel = json.loads(sel_path.read_text(encoding="utf-8-sig"))
                    sel_roi = sel.get("recognized_roi_norm") or sel.get("roi_norm")
                    if isinstance(sel_roi, list) and not _is_full_roi(sel_roi):
                        keyframes = [
                            kf.model_copy(
                                update={
                                    "image_path": str(
                                        resolved_dir / "selected_frames" / f"{kf.frame_id}.png"
                                    )
                                }
                            )
                            if (
                                resolved_dir / "selected_frames" / f"{kf.frame_id}.png"
                            ).is_file()
                            else kf
                            for kf in keyframes
                        ]
                except (OSError, ValueError):
                    pass
            mode = EnhanceMode(effective_enhance or photo_enhance)
            with tempfile.TemporaryDirectory(
                prefix="vs-enhanced-assets-",
                ignore_cleanup_errors=True,
            ) as staging_tmp:
                staging = Path(staging_tmp)
                if assets_dir.is_dir():
                    shutil.copytree(assets_dir, staging, dirs_exist_ok=True)
                self._recrop_figures_for_export(
                    document, keyframes, resolved_dir, staging, mode
                )
                result = export_document(
                    document,
                    target,
                    effective_opts,
                    source_assets_dir=staging,
                    isolate_format_errors=isolate_format_errors,
                    cancel_token=cancel_token,
                )
                self._record_export_artifacts(
                    resolved_dir, result, merge_existing=True
                )
                return result

        result = export_document(
            document,
            target,
            effective_opts,
            source_assets_dir=assets_dir,
            isolate_format_errors=isolate_format_errors,
            cancel_token=cancel_token,
        )
        self._record_export_artifacts(resolved_dir, result, merge_existing=True)
        return result
