"""Top-level orchestration facade wiring Stage 0-6 across modular coordinators."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from video_scribe import (
    pipeline_import_export,
    pipeline_revision,
    pipeline_scan_extract,
)
from video_scribe.batch import BatchCollectionResult, run_batch_collection
from video_scribe.cancellation import CancelToken, raise_if_cancelled
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.export import (
    ReportArtifact,
    export_document,
    export_inspection_report,
)
from video_scribe.ingest.enhance import EnhanceMode
from video_scribe.ingest.extractor import (
    ExtractionOutcome,
    RoiDetectorFn,
    extract_keyframes,
    inspect_video,
    plan_segments,
)
from video_scribe.ingest.images import IMAGE_SEQUENCE_CODEC, ImageSortMode
from video_scribe.ingest.probe import probe_video
from video_scribe.ingest.subtitles import AudioTranscriberFn
from video_scribe.pipeline_common import (
    _PRE_EXTRACT_STAGES,
    _REVISABLE_STAGES,
    PipelineError,
    PipelineResult,
    RecognitionNotConfiguredError,
    RevisionApplyResult,
    ScanResult,
    SelectionValidationError,
    _accepts_keyword,
    _coerce_batch_entries,
    _is_full_roi,
    _plain_job_dir_name,
    _roi_equal,
    _write_json_atomic,
    make_job_id,
    normalize_roi_norm,
    record_export_artifacts,
    require_merged_document,
    require_revisable_stage,
    resolve_existing_job_dir,
    resolve_work_dir,
    write_stitch_decisions,
)
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.recognition.openai_vlm import (
    OpenAIVLMRecognizer,
    SyncOpenAIBoundaryArbiter,
    is_local_endpoint,
    recognition_is_configured,
)
from video_scribe.recognition.sidecar import SidecarRecognizer
from video_scribe.revision import BlockReviserFn, RevisionPatch, RevisionPlan
from video_scribe.schemas.document_ir import BatchRecognitionResult, MergedDocument
from video_scribe.schemas.export import ExportFormat, ExportOptions, ExportResult
from video_scribe.schemas.pipeline import InspectReport, JobManifest, JobStatus, StageName
from video_scribe.schemas.video import KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.job_lock import acquire_job_lock
from video_scribe.state.store import JobStore, utc_now_iso

__all__ = [
    "AudioTranscriberFn",
    "BatchCollectionResult",
    "EnhanceMode",
    "ExtractionOutcome",
    "PipelineError",
    "PipelineResult",
    "RecognitionNotConfiguredError",
    "ReportArtifact",
    "RevisionApplyResult",
    "RoiDetectorFn",
    "ScanResult",
    "SelectionValidationError",
    "VideoScribePipeline",
    "_PRE_EXTRACT_STAGES",
    "_REVISABLE_STAGES",
    "_accepts_keyword",
    "_coerce_batch_entries",
    "_is_full_roi",
    "_plain_job_dir_name",
    "_roi_equal",
    "_write_json_atomic",
    "export_document",
    "export_inspection_report",
    "extract_keyframes",
    "inspect_video",
    "make_job_id",
    "normalize_roi_norm",
    "plan_segments",
    "probe_video",
]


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
        privacy_authorization: Any | None = None,
        privacy_gateway_transport: Any | None = None,
        privacy_ocr_provider: Any | None = None,
        privacy_dns_resolver: Any | None = None,
        privacy_local_ocr: Literal["off", "auto", "on"] = "auto",
    ) -> None:
        self.config = config if config is not None else AppConfig()
        self.work_root = Path(work_root) if work_root is not None else Path("work")
        self.recognizer = recognizer
        self.detector_factory = detector_factory
        self.roi_detector = roi_detector
        self.stitcher_factory = stitcher_factory
        self.privacy_authorization = privacy_authorization
        self.privacy_gateway_transport = privacy_gateway_transport
        self.privacy_ocr_provider = privacy_ocr_provider
        self.privacy_dns_resolver = privacy_dns_resolver
        ocr_mode = str(privacy_local_ocr).strip().lower()
        if ocr_mode not in {"off", "auto", "on"}:
            raise ValueError(
                f"privacy_local_ocr must be 'off', 'auto', or 'on': {privacy_local_ocr!r}"
            )
        self.privacy_local_ocr: Literal["off", "auto", "on"] = ocr_mode  # type: ignore[assignment]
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

    def _init_or_reuse_video_manifest(
        self,
        meta: VideoMeta,
        *,
        job_id: str | None,
        mode: MotionMode,
        work_dir: Path | None,
    ) -> tuple[JobStore, JobManifest]:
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
                    "(sha256_head mismatch); choose a new --job-id/--work-dir"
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
        return store, manifest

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
        resolved_id = job_id or make_job_id(meta)
        target = Path(work_dir) if work_dir is not None else self.work_root / resolved_id
        with acquire_job_lock(target, operation="extract"):
            store, manifest = self._init_or_reuse_video_manifest(
                meta, job_id=job_id, mode=mode, work_dir=target
            )
            return self._continue(
                store, manifest, path, output_dir=output_dir,
                photo_enhance=photo_enhance, cancel_token=cancel_token,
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
        resolved_id = job_id or make_job_id(meta)
        target = Path(work_dir) if work_dir is not None else self.work_root / resolved_id
        with acquire_job_lock(target, operation="scan"):
            store, manifest = self._init_or_reuse_video_manifest(
                meta, job_id=job_id, mode=mode, work_dir=target
            )
            try:
                keyframes, manifest = self._ensure_keyframes(
                    store, manifest, path, cancel_token=cancel_token
                )
                raise_if_cancelled(cancel_token)
            except Exception as exc:
                pipeline_scan_extract.handle_job_error(
                    store, exc, include_type_on_cancel=False
                )
                raise
            return pipeline_scan_extract.write_scan_batches_plan(
                self, store, manifest, keyframes, source_path_str=str(path),
                final_status=final_status,
                progress_prefix=f"Scan complete: {len(keyframes)} keyframes",
                cancel_token=cancel_token,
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
        return pipeline_scan_extract.prepare_image_sequence_job(
            self, inputs, job_id=job_id, mode=mode, sort_mode=sort_mode, recursive=recursive,
            work_dir=work_dir, dedup_burst=dedup_burst, dewarp=dewarp, cancel_token=cancel_token,
        )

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
            inputs, job_id=job_id, mode=mode, sort_mode=sort_mode, recursive=recursive,
            work_dir=work_dir, dedup_burst=dedup_burst, dewarp=dewarp, cancel_token=cancel_token,
        )
        return self._continue(
            store, manifest, Path(manifest.video_meta.path),
            output_dir=output_dir, photo_enhance=photo_enhance, cancel_token=cancel_token,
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
            inputs, job_id=job_id, mode=mode, sort_mode=sort_mode, recursive=recursive,
            work_dir=work_dir, dedup_burst=dedup_burst, dewarp=dewarp, cancel_token=cancel_token,
        )
        return pipeline_scan_extract.write_scan_batches_plan(
            self,
            store,
            manifest,
            keyframes,
            source_path_str=manifest.video_meta.path,
            final_status=final_status,
            progress_prefix=f"Image scan complete: {len(keyframes)} image(s)",
            cancel_token=cancel_token,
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
        return pipeline_import_export.import_batches(
            self, batches_source, job_id, work_dir=work_dir, output_dir=output_dir,
            run_stitch_export=run_stitch_export, photo_enhance=photo_enhance,
        )

    def resume(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        video_path: Path | None = None,
        output_dir: Path | None = None,
    ) -> PipelineResult:
        target = self._resolve_work_dir(job_id, work_dir)
        with acquire_job_lock(target, operation="resume"):
            store = JobStore(target)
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
                    store, manifest, Path(manifest.video_meta.path), output_dir=output_dir
                )
            path = (
                Path(video_path)
                if video_path is not None
                else Path(manifest.video_meta.path)
            )
            if not path.is_file():
                raise FileNotFoundError(f"Source video not found for resume: {path}")
            meta = probe_video(path)
            previous_sha = manifest.video_meta.sha256_head
            if previous_sha and meta.sha256_head and previous_sha != meta.sha256_head:
                raise PipelineError(
                    "Source video fingerprint changed since this job started; "
                    "refusing to resume"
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
        return pipeline_import_export.re_export(
            self,
            job_id,
            work_dir=work_dir,
            output_dir=output_dir,
            options=options,
            photo_enhance=photo_enhance,
        )

    @staticmethod
    def _recrop_figures_for_export(
        document: MergedDocument,
        keyframes: list[KeyframeRecord],
        work_dir: Path,
        staging_dir: Path,
        mode: EnhanceMode,
        *,
        z1_frame_paths: Mapping[str, Path] | None = None,
        prefer_clean_z1: bool = True,
        watermark_attenuation: str = "off",
    ) -> int:
        return pipeline_import_export.recrop_figures_for_export(
            document,
            keyframes,
            work_dir,
            staging_dir,
            mode,
            z1_frame_paths=z1_frame_paths,
            prefer_clean_z1=prefer_clean_z1,
            watermark_attenuation=watermark_attenuation,
        )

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
        """Build a standalone HTML inspection report from persisted job artifacts."""
        return pipeline_import_export.generate_report(
            self,
            job_id,
            work_dir=work_dir,
            output_dir=output_dir,
            embed_keyframes=embed_keyframes,
            report_filename=report_filename,
            locale=locale,
        )

    def resolve_report_serve_target(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
    ) -> tuple[Path, str]:
        """Resolve an existing job's report directory & filename without overwriting HTML."""
        return pipeline_import_export.resolve_report_serve_target(
            self, job_id, work_dir=work_dir
        )

    def _resolve_review_input(
        self,
        review_path: str | Path | None,
        job_id: str | None,
        work_dir: Path | None,
    ) -> tuple[Path, Path | None]:
        return pipeline_revision.resolve_review_input(
            self, review_path, job_id, work_dir
        )

    def plan_revision(
        self,
        review_path: str | Path | None = None,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        plan_output_path: Path | None = None,
    ) -> RevisionPlan:
        """Build (and persist) the zero-VLM revision plan for a review file."""
        return pipeline_revision.plan_revision(
            self,
            review_path=review_path,
            job_id=job_id,
            work_dir=work_dir,
            plan_output_path=plan_output_path,
        )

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
        return pipeline_revision.apply_revision_patch(
            self, patch_source, job_id=job_id, work_dir=work_dir, output_dir=output_dir,
            review_path=review_path, export_options=export_options, run_export=run_export,
            generate_report=generate_report, report_locale=report_locale,
            embed_keyframes=embed_keyframes, photo_enhance=photo_enhance,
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
        return pipeline_revision.revise_with_vlm(
            self, review_path=review_path, job_id=job_id, work_dir=work_dir, output_dir=output_dir,
            reviser=reviser, export_options=export_options, run_export=run_export,
            generate_report=generate_report, report_locale=report_locale,
            embed_keyframes=embed_keyframes, photo_enhance=photo_enhance,
        )

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _load_batches(source: Path) -> list[BatchRecognitionResult]:
        return pipeline_import_export.load_batches(source)

    @staticmethod
    def _validate_batches(
        batches: list[BatchRecognitionResult], keyframe_ids: set[str]
    ) -> list[BatchRecognitionResult]:
        return pipeline_import_export.validate_batches(batches, keyframe_ids)

    @staticmethod
    def _image_keyframes_intact(
        keyframes: Sequence[KeyframeRecord], work_dir: Path
    ) -> bool:
        return pipeline_scan_extract.image_keyframes_intact(keyframes, work_dir)

    def _validate_image_sequence_ready(
        self, store: JobStore, manifest: JobManifest
    ) -> list[KeyframeRecord]:
        return pipeline_scan_extract.validate_image_sequence_ready(store, manifest)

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
        return resolve_work_dir(self.work_root, job_id, work_dir)

    def _resolve_existing_job_dir(
        self,
        job_id: str | None,
        work_dir: Path | None,
        inferred_job_id: str | None = None,
    ) -> Path:
        return resolve_existing_job_dir(
            self.work_root, job_id, work_dir, inferred_job_id=inferred_job_id
        )

    @staticmethod
    def _require_revisable_stage(
        manifest: JobManifest | None, work_dir: Path
    ) -> JobManifest:
        return require_revisable_stage(manifest, work_dir)

    @staticmethod
    def _require_merged_document(store: JobStore) -> MergedDocument:
        return require_merged_document(store)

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
        return pipeline_revision.apply_patch_and_cascade(
            self, patch=patch, store=store, manifest=manifest, document=document,
            keyframes=keyframes, source=source, review_path=review_path, output_dir=output_dir,
            export_options=export_options, run_export=run_export, generate_report=generate_report,
            report_locale=report_locale, embed_keyframes=embed_keyframes,
            cached_block_ids=cached_block_ids, photo_enhance=photo_enhance,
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
            self, input_dir, collection_id=collection_id, title=title, recursive=recursive,
            mode=mode, sort_mode=sort_mode, work_dir=work_dir, output_dir=output_dir,
            export_options=export_options, photo_enhance=photo_enhance, dedup_burst=dedup_burst,
            dewarp=dewarp, subtitles=subtitles, asr_model=asr_model, asr_base_url=asr_base_url,
            asr_api_key=asr_api_key, asr_language=asr_language, asr_force=asr_force,
            include_toc=include_toc, generate_report=generate_report, report_locale=report_locale,
            continue_on_error=continue_on_error, transcriber_fn=transcriber_fn,
            progress=self._progress, cancel_token=cancel_token,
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

    def _build_recognizer(
        self, *, photo_enhance: str | None = None, **privacy_kwargs: Any
    ) -> RecognizerBackend:
        effective = self._effective_recognition_config()
        if photo_enhance is not None:
            effective = effective.model_copy(
                update={"photo_enhance": str(photo_enhance).strip().lower()}
            )
        privacy_enabled = bool(
            privacy_kwargs.get("privacy_gateway") is not None
            or (
                privacy_kwargs.get("privacy_context") is not None
                and getattr(privacy_kwargs["privacy_context"], "enabled", False)
            )
        )
        if not privacy_enabled and not recognition_is_configured(effective):
            raise RecognitionNotConfiguredError(
                "No VLM API key configured; set VIDEO_SCRIBE_VLM_API_KEY in the "
                "environment or recognition.api_key in YAML"
            )
        if effective.provider == "sidecar":
            return SidecarRecognizer(effective, **privacy_kwargs)
        return OpenAIVLMRecognizer(effective, **privacy_kwargs)

    def _build_stitcher(
        self,
        *,
        allow_llm_arbiter: bool = True,
        cancel_token: CancelToken | None = None,
        **privacy_kwargs: Any,
    ) -> Any:
        arbiter = None
        if allow_llm_arbiter and self.config.stitching.enable_llm_arbiter:
            effective = self._effective_recognition_config()
            if effective.provider != "sidecar" and recognition_is_configured(effective):
                arbiter = SyncOpenAIBoundaryArbiter(
                    effective, cancel_token=cancel_token, **privacy_kwargs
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
        write_stitch_decisions(store, decisions)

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
        with acquire_job_lock(store.work_dir, operation="continue"):
            return pipeline_scan_extract.continue_job(
                self, store, manifest, video_path, output_dir=output_dir,
                photo_enhance=photo_enhance, cancel_token=cancel_token,
            )

    @staticmethod
    def _effective_keyframes_for_roi(
        store: JobStore,
        keyframes: Sequence[KeyframeRecord],
        roi_norm: Sequence[float],
    ) -> list[KeyframeRecord]:
        return pipeline_scan_extract.effective_keyframes_for_roi(
            store, keyframes, roi_norm
        )

    @staticmethod
    def _record_export_artifacts(
        work_dir: Path,
        export_result: ExportResult,
        *,
        merge_existing: bool = False,
    ) -> None:
        record_export_artifacts(work_dir, export_result, merge_existing=merge_existing)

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
        target = self._resolve_existing_job_dir(job_id, work_dir)
        with acquire_job_lock(target, operation="extract_from_scan"):
            return pipeline_scan_extract.extract_from_scan(
                self, job_id=job_id, work_dir=target, keep_frame_ids=keep_frame_ids,
                roi_norm=roi_norm, output_dir=output_dir, export_options=export_options,
                isolate_format_errors=isolate_format_errors, generate_report=generate_report,
                report_lang=report_lang, photo_enhance=photo_enhance, cancel_token=cancel_token,
            )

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
        """Re-run export for a completed job over selected/requested formats."""
        return pipeline_import_export.reexport_job(
            self, job_id=job_id, work_dir=work_dir, output_dir=output_dir,
            export_options=export_options, formats=formats,
            isolate_format_errors=isolate_format_errors, photo_enhance=photo_enhance,
            cancel_token=cancel_token,
        )
