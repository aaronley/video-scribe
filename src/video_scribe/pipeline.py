"""Top-level orchestration of probe, scan, recognition, stitch, and export."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.export import export_document
from video_scribe.ingest.extractor import (
    ExtractionOutcome,
    RoiDetectorFn,
    extract_keyframes,
    inspect_video,
    plan_segments,
)
from video_scribe.ingest.probe import probe_video
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.recognition.batcher import BatchRecognizer
from video_scribe.recognition.openai_vlm import OpenAIVLMRecognizer, SyncOpenAIBoundaryArbiter
from video_scribe.schemas.document_ir import BatchRecognitionResult, MergedDocument
from video_scribe.schemas.export import ExportOptions, ExportResult
from video_scribe.schemas.pipeline import (
    InspectReport,
    JobManifest,
    JobStatus,
    StageName,
)
from video_scribe.schemas.video import KeyframeRecord, MotionMode, VideoMeta
from video_scribe.state.store import JobStore, utc_now_iso


class PipelineError(RuntimeError):
    """Raised when the pipeline cannot continue in a safe, resumable way."""


class RecognitionNotConfiguredError(PipelineError):
    """Raised when no VLM backend or API key is available."""


@dataclass(slots=True)
class PipelineResult:
    job_id: str
    work_dir: Path
    manifest: JobManifest
    keyframes: list[KeyframeRecord]
    batches: list[BatchRecognitionResult]
    document: MergedDocument
    export_result: ExportResult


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
    ) -> PipelineResult:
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
        return self._continue(store, manifest, path, output_dir=output_dir)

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
    ) -> ExportResult:
        store = JobStore(self._resolve_work_dir(job_id, work_dir))
        document = store.load_merged_document()
        if document is None:
            raise PipelineError(
                f"No merged document found in {store.work_dir}; run extract/resume first"
            )
        export_options = options if options is not None else self.config.export
        target = Path(output_dir) if output_dir is not None else store.work_dir / "output"
        return export_document(
            document,
            target,
            export_options,
            source_assets_dir=store.assets_dir,
        )

    # ------------------------------------------------------------------ internals
    def _resolve_work_dir(self, job_id: str | None, work_dir: Path | None) -> Path:
        if work_dir is not None:
            return Path(work_dir)
        if job_id is None:
            raise PipelineError("Provide a job id (positional) or an explicit --work-dir")
        return self.work_root / job_id

    def _effective_recognition_config(self) -> RecognitionConfig:
        """Recognition config with env fallbacks applied (shared with the stitcher)."""
        config = self.config.recognition
        api_key = (
            config.api_key
            or os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", "")
            or os.environ.get("OPENAI_API_KEY", "")
        ).strip()
        base_url = (
            config.base_url
            or os.environ.get("VIDEO_SCRIBE_VLM_BASE_URL", "")
            or os.environ.get("OPENAI_BASE_URL", "")
        ).strip()
        return config.model_copy(update={"api_key": api_key, "base_url": base_url})

    def _build_recognizer(self) -> OpenAIVLMRecognizer:
        effective = self._effective_recognition_config()
        if not effective.api_key:
            raise RecognitionNotConfiguredError(
                "No VLM API key configured; set VIDEO_SCRIBE_VLM_API_KEY in the environment "
                "or recognition.api_key in YAML"
            )
        return OpenAIVLMRecognizer(effective)

    def _build_stitcher(self) -> Any:
        arbiter = None
        if self.config.stitching.enable_llm_arbiter:
            effective = self._effective_recognition_config()
            if effective.api_key:
                arbiter = SyncOpenAIBoundaryArbiter(effective)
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
        if not decisions:
            return
        serialized = [
            decision.model_dump(mode="json")
            if hasattr(decision, "model_dump")
            else decision
            for decision in decisions
        ]
        path = store.work_dir / "stitch_decisions.json"
        path.write_text(json.dumps(serialized, ensure_ascii=False, indent=2), encoding="utf-8")

    def _continue(
        self,
        store: JobStore,
        manifest: JobManifest,
        video_path: Path,
        *,
        output_dir: Path | None,
    ) -> PipelineResult:
        try:
            keyframes = store.load_keyframes()
            plans = plan_segments(
                manifest.video_meta.duration_sec,
                segment_duration_sec=self.config.ingest.segment_duration_sec,
                segment_overlap_sec=self.config.ingest.segment_overlap_sec,
            )
            final_segment = plans[-1].index if plans else -1
            needs_scan = (
                not keyframes
                or manifest.current_stage in {StageName.INIT, StageName.PROBE, StageName.SCAN}
                or manifest.last_completed_segment < final_segment
            )
            if needs_scan:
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
                )
                batches = batcher.run(keyframes)
            refreshed = store.update_manifest(
                current_stage=StageName.RECOGNIZE,
                total_batches=len(batches),
                completed_batches=len(batches),
            )
            if refreshed is not None:
                manifest = refreshed

            self._progress("Stage 4: stitching document blocks")
            document = store.load_merged_document()
            if document is not None:
                self._progress("Stage 4: reusing stored merged document")
            if document is None:
                try:
                    stitcher = self._build_stitcher()
                    stitched = stitcher.stitch(
                        batches,
                        job_id=manifest.job_id,
                        source_video=str(video_path),
                        detected_mode=manifest.detected_mode,
                        keyframes_by_id={record.frame_id: record for record in keyframes},
                        assets_dir=store.assets_dir,
                        diagram_mode=self.config.export.diagram_mode,
                    )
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
        except Exception as exc:
            store.update_manifest(
                status=JobStatus.FAILED,
                error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
            )
            raise
