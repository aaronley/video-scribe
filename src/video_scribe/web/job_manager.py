"""Background worker manager, job lifecycle state machine, and upload reservations."""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from video_scribe.cancellation import CancelReason, CancelToken, JobCancelledError
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.export.report import SUPPORTED_REPORT_LOCALES
from video_scribe.pipeline import VideoScribePipeline, _accepts_keyword
from video_scribe.recognition.openai_vlm import recognition_is_configured
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.pipeline import JobStatus
from video_scribe.schemas.video import KeyframeRecord
from video_scribe.web.http_security import next_tmp_seq
from video_scribe.web.job_execution import (
    apply_rescan_roi_selection,
    build_extract_from_scan_options,
    build_job_config,
    build_plan_only_response,
    build_submission_record,
    cancel_tokens_and_cleanup_patches,
    compute_confirm_total_batches,
    execute_job_operation,
    parse_optional_rescan_roi,
    prepare_resume_selection,
    prepare_revision_enqueue,
    reconcile_cancelled_manifest,
    update_manifest_for_control,
    validate_confirm_extract_request,
    validate_confirm_selection_and_formats,
    validate_revision_target_state,
)
from video_scribe.web.job_models import (
    _SUPPORTED_REVISION_MODES,
    _UPLOAD_ID_RE,
    MAX_FILES_PER_UPLOAD,
    MAX_JOB_LOGS,
    MAX_TOTAL_UPLOADS,
    JobBusyError,
    JobLane,
    RevisionNotFoundError,
    StudioJobRecord,
    _collect_known_secrets,
    _declares_keyword,
    _utc_now_iso,
    apply_recognition_overrides,
    choose_unique_upload_target,
    classify_job_lane,
    drain_queued_jobs_for_shutdown,
    handle_worker_cancelled,
    handle_worker_completed,
    handle_worker_failed,
    parse_common_job_options,
    parse_export_formats_list,
    pop_next_runnable_job_id,
    remove_all_from_queue,
    resolve_job_dirs,
)
from video_scribe.web.job_store_views import (
    build_job_artifacts_payload,
    build_job_detail_payload,
    build_job_frames_payload,
    check_source_payload,
    format_frame_label,
    merge_job_summaries,
    read_report_status_payload,
    read_review_payload,
    resolve_artifact_path,
    resolve_frame_image_path,
    resolve_report_asset,
    save_review_payload,
    scan_historical_jobs,
    summarize_review,
)
from video_scribe.web.settings_store import StudioSettingsStore


class StudioJobManager:
    """Sequential background worker and read-only job/artifact resolver."""

    def __init__(
        self,
        *,
        base_config: AppConfig | None = None,
        work_root: Path | str = Path("work"),
        output_root: Path | str = Path("output"),
        pipeline_factory: Callable[..., Any] | None = None,
        default_lang: str = "zh",
        max_logs: int = MAX_JOB_LOGS,
        strict_ai_check: bool | None = None,
        settings_store: StudioSettingsStore | None = None,
    ) -> None:
        self._base_config = base_config if base_config is not None else AppConfig()
        self._work_root = Path(work_root).resolve()
        self._output_root = Path(output_root).resolve()
        self._uploads_root = (self._work_root / "_uploads").resolve()
        self._pipeline_factory = pipeline_factory
        self._default_lang = default_lang if default_lang in SUPPORTED_REPORT_LOCALES else "zh"
        self._max_logs = max(1, int(max_logs))
        self._strict_ai_check = strict_ai_check
        self._settings_store = settings_store
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, StudioJobRecord] = {}
        self._heavy_queue: deque[str] = deque()
        self._queue = self._heavy_queue
        self._light_queue: deque[str] = deque()
        self._active_tokens: dict[str, tuple[str, CancelToken]] = {}
        self._running_job_ids: set[str] = set()
        self._stopping = self._stopped = False
        self._heavy_worker: threading.Thread | None = None
        self._light_worker: threading.Thread | None = None
        self._upload_lock = threading.Lock()
        self._review_io_lock = threading.Lock()
        self._idempotency_lock = threading.Lock()
        self._idempotency_records: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        self._inflight_uploads: set[Path] = set()
        self._total_uploaded_files = 0

    def set_storage_roots(self, work_root: Path, output_root: Path) -> None:
        with self._lock:
            self._work_root = Path(work_root).resolve()
            self._output_root = Path(output_root).resolve()
            self._uploads_root = (self._work_root / "_uploads").resolve()

    def update_base_config(self, config: AppConfig) -> None:
        with self._lock:
            self._base_config = config

    def active_job_ids(self) -> set[str]:
        with self._lock:
            active = {
                jid
                for jid, rec in self._jobs.items()
                if rec.status in {"queued", "running", "scanning", "extracting"}
            }
            return active | self._running_job_ids

    def has_active_jobs(self) -> bool:
        return bool(self.active_job_ids())

    def _is_job_busy_locked(self, job_id: str) -> bool:
        record = self._jobs.get(job_id)
        return (
            (record is not None and record.status in {"queued", "running"})
            or job_id in self._active_tokens
            or job_id in self._running_job_ids
        )

    def _effective_recognition_config_for_check(
        self, overrides: dict[str, Any] | None = None
    ) -> RecognitionConfig:
        with self._lock:
            rec, store = self._base_config.recognition, self._settings_store
        if store is not None:
            rec = store.apply_to_recognition_config(rec)
        if overrides:
            return apply_recognition_overrides(
                rec,
                provider=overrides.get("provider"),
                base_url=overrides.get("base_url"),
                model=overrides.get("model"),
                api_key=overrides.get("api_key"),
                apply_env_fallback=True,
            )
        return apply_recognition_overrides(rec, apply_env_fallback=True)

    @property
    def work_root(self) -> Path:
        return self._work_root

    @property
    def output_root(self) -> Path:
        return self._output_root

    @property
    def uploads_root(self) -> Path:
        return self._uploads_root

    @property
    def is_stopping(self) -> bool:
        with self._lock:
            return self._stopping or self._stopped

    @property
    def _worker(self) -> threading.Thread | None:
        return self._heavy_worker

    @_worker.setter
    def _worker(self, value: threading.Thread | None) -> None:
        self._heavy_worker = value

    def _ensure_worker_locked(self, lane: JobLane = "heavy") -> None:
        worker = self._light_worker if lane == "light" else self._heavy_worker
        if worker is None or not worker.is_alive():
            worker = threading.Thread(
                target=self._worker_loop,
                args=(lane,),
                name=f"vs-studio-worker-{lane}",
                daemon=True,
            )
            if lane == "light":
                self._light_worker = worker
            else:
                self._heavy_worker = worker
            worker.start()

    def begin_shutdown(self) -> list[str]:
        """Enter shutdown mode, reject future jobs, and cancel queued unstarted jobs."""
        with self._cond:
            self._stopping = True
            cancelled, patch_paths = drain_queued_jobs_for_shutdown(
                (self._heavy_queue, self._light_queue), self._jobs
            )
            active_tokens = [token for _run_id, token in self._active_tokens.values()]
            self._cond.notify_all()
        cancel_tokens_and_cleanup_patches(active_tokens, patch_paths)
        return cancelled

    def stop(self, timeout: float = 5.0) -> None:
        """Stop accepting jobs, cancel queued jobs, and join both lane workers."""
        self.begin_shutdown()
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            workers = (self._heavy_worker, self._light_worker)
            self._stopped = True
        current = threading.current_thread()
        for worker in workers:
            if worker is None or worker is current:
                continue
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._cond:
            self._active_tokens.clear()
            self._running_job_ids.clear()
            self._cond.notify_all()

    def validate_upload_id(self, raw_upload_id: str | None) -> str:
        if raw_upload_id is None or not raw_upload_id.strip():
            upload_id = f"up_{secrets.token_hex(8)}"
        else:
            upload_id = raw_upload_id.strip()
            if not _UPLOAD_ID_RE.fullmatch(upload_id):
                raise ValueError("Invalid X-VS-Upload-Id")
        candidate = (self._uploads_root / upload_id).resolve()
        if not candidate.is_relative_to(self._uploads_root):
            raise ValueError("Upload directory escapes uploads root")
        return upload_id

    def reserve_upload_destination(
        self, upload_id: str, sanitized_filename: str
    ) -> tuple[Path, Path, str]:
        """Reserve a unique destination path and ``.part`` staging path under lock."""
        upload_dir = (self._uploads_root / upload_id).resolve()
        if not upload_dir.is_relative_to(self._uploads_root):
            raise ValueError("Upload directory escapes uploads root")
        with self._upload_lock:
            if self._total_uploaded_files >= MAX_TOTAL_UPLOADS:
                raise OverflowError("Server lifetime upload file limit exceeded")
            upload_dir.mkdir(parents=True, exist_ok=True)
            existing_count = sum(
                1
                for entry in upload_dir.iterdir()
                if entry.is_file()
                and not entry.name.startswith(".")
                and not entry.name.endswith(".part")
            )
            inflight_in_dir = sum(1 for p in self._inflight_uploads if p.parent == upload_dir)
            if existing_count + inflight_in_dir >= MAX_FILES_PER_UPLOAD:
                raise OverflowError("Per-upload file limit exceeded")
            target, candidate_name = choose_unique_upload_target(
                upload_dir, sanitized_filename, self._inflight_uploads
            )
            self._inflight_uploads.add(target)
            self._total_uploaded_files += 1
            tid = threading.get_ident()
            part_name = f".{candidate_name}.{os.getpid()}.{tid}.{next_tmp_seq()}.part"
            return target, upload_dir / part_name, candidate_name

    def release_upload_reservation(self, target: Path, *, committed: bool) -> None:
        with self._upload_lock:
            self._inflight_uploads.discard(target)
            if not committed and self._total_uploaded_files > 0:
                self._total_uploaded_files -= 1

    def resolve_job_dirs(self, job_id: str) -> tuple[Path, Path, Path | None]:
        return resolve_job_dirs(self._work_root, self._output_root, job_id)

    def _scan_historical_jobs(self) -> dict[str, dict[str, Any]]:
        return scan_historical_jobs(
            self._work_root, self._output_root, self._base_config.recognition.api_key
        )

    def list_jobs(self) -> list[dict[str, Any]]:
        historical = self._scan_historical_jobs()
        with self._lock:
            active_records = list(self._jobs.values())
        return merge_job_summaries(
            historical, active_records, self._work_root, self._output_root
        )

    def _summarize_review(self, work_dir: Path, validated_id: str) -> dict[str, Any]:
        return summarize_review(work_dir, validated_id, self._review_io_lock)

    def read_review_payload(self, job_id: str) -> dict[str, Any]:
        return read_review_payload(
            self._work_root, self._output_root, job_id, self._review_io_lock
        )

    def save_review_payload(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return save_review_payload(
            self._work_root, self._output_root, job_id, payload, self._review_io_lock
        )

    def read_report_status_payload(self, job_id: str) -> dict[str, Any]:
        return read_report_status_payload(self._work_root, self._output_root, job_id)

    def get_job_detail(self, job_id: str) -> dict[str, Any] | None:
        work_dir, _so, _eo = self.resolve_job_dirs(job_id)
        with self._lock:
            record = self._jobs.get(work_dir.name)
            active_snapshot = record.to_detail_snapshot() if record is not None else None
        return build_job_detail_payload(
            work_root=self._work_root,
            output_root=self._output_root,
            job_id=job_id,
            active_snapshot=active_snapshot,
            base_api_key=self._base_config.recognition.api_key,
            review_io_lock=self._review_io_lock,
        )

    def resolve_artifact_path(self, job_id: str, raw_name: str) -> tuple[int, Path | None]:
        return resolve_artifact_path(self._work_root, self._output_root, job_id, raw_name)

    def resolve_report_asset(self, job_id: str, raw_relpath: str) -> tuple[int, Path | None]:
        return resolve_report_asset(self._work_root, self._output_root, job_id, raw_relpath)

    def _parse_common_job_options(self, payload: dict[str, Any]) -> dict[str, Any]:
        return parse_common_job_options(payload, self._default_lang)

    def check_source(self, payload: dict[str, Any]) -> dict[str, Any]:
        return check_source_payload(payload)

    def submit(self, payload: dict[str, Any]) -> StudioJobRecord:
        """Validate job payload and enqueue for sequential execution."""
        record = build_submission_record(
            payload,
            uploads_root=self._uploads_root,
            base_config=self._base_config,
            default_lang=self._default_lang,
            max_logs=self._max_logs,
            strict_ai_check=self._strict_ai_check,
            has_pipeline_factory=(self._pipeline_factory is not None),
            resolve_job_dirs_fn=self.resolve_job_dirs,
            effective_rec_fn=self._effective_recognition_config_for_check,
        )
        with self._cond:
            if self._stopping or self._stopped:
                raise RuntimeError("Server is shutting down")
            if (
                record.job_id in self._jobs
                or record.job_id in self._active_tokens
                or record.job_id in self._running_job_ids
            ):
                raise FileExistsError(f"Job {record.job_id!r} already exists in this session")
            lane = classify_job_lane(record.source_kind, record.options)
            record.lane = lane
            self._jobs[record.job_id] = record
            if lane == "light":
                self._light_queue.append(record.job_id)
            else:
                self._heavy_queue.append(record.job_id)
            self._ensure_worker_locked(lane)
            self._cond.notify_all()
        return record

    def _validate_revision_target(self, job_id: str) -> tuple[Path, Path, Path | None, str]:
        work_dir, studio_out, eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        with self._lock:
            existing = self._jobs.get(validated_id)
            if self._is_job_busy_locked(validated_id):
                raise JobBusyError(f"Job {validated_id!r} is currently busy")
        validate_revision_target_state(work_dir, validated_id, existing)
        return work_dir, studio_out, eff_out, validated_id

    def revise_job(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Plan or enqueue a revision (``plan_only``, ``apply_patch``, or ``vlm``)."""
        if not isinstance(payload, dict):
            raise ValueError("Revision payload must be a JSON object")
        work_dir, studio_out, eff_out, validated_id = self._validate_revision_target(job_id)
        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in _SUPPORTED_REVISION_MODES:
            raise ValueError(f"Invalid revision mode {mode!r}; use plan_only, apply_patch, or vlm")
        if mode == "plan_only":
            if self.is_stopping:
                raise RuntimeError("Server is shutting down")
            pipeline = self._instantiate_pipeline(
                self._base_config, lambda _msg: None, job_id=validated_id
            )
            return build_plan_only_response(pipeline, validated_id, work_dir)
        target_out = eff_out if eff_out is not None else studio_out
        patch_path, known_secrets, rev_options = prepare_revision_enqueue(
            payload,
            mode=mode,
            work_dir=work_dir,
            validated_id=validated_id,
            base_api_key=self._base_config.recognition.api_key,
            default_lang=self._default_lang,
        )
        try:
            with self._cond:
                record = self._enqueue_existing_or_new_record_locked(
                    validated_id=validated_id,
                    work_dir=work_dir,
                    target_out=target_out,
                    stage="queued",
                    known_secrets=known_secrets,
                    options=rev_options,
                    log_message=f"Queued revision ({mode}) for {validated_id}",
                )
        except BaseException:
            if patch_path is not None:
                patch_path.unlink(missing_ok=True)
            raise
        return {
            "ok": True,
            "mode": mode,
            "job_id": record.job_id,
            "status": record.status,
            "stage": record.stage,
        }

    def _enqueue_existing_or_new_record_locked(
        self,
        *,
        validated_id: str,
        work_dir: Path,
        target_out: Path,
        stage: str,
        known_secrets: tuple[str, ...],
        options: dict[str, Any],
        log_message: str,
        allow_paused_unwind: bool = False,
    ) -> StudioJobRecord:
        if self._stopping or self._stopped:
            raise RuntimeError("Server is shutting down")
        record = self._jobs.get(validated_id)
        if record is not None and record.status in {"queued", "running"}:
            raise JobBusyError(f"Job {validated_id!r} is currently {record.status}")
        if not (allow_paused_unwind and record is not None and record.status == "paused"):
            if validated_id in self._active_tokens or validated_id in self._running_job_ids:
                raise JobBusyError(f"Job {validated_id!r} is still unwinding")
        if record is None:
            hist = self._scan_historical_jobs().get(validated_id)
            record = StudioJobRecord(
                job_id=validated_id,
                source_kind=(hist["source_kind"] if hist else "video"),
                source_display=(hist["source_display"] if hist else validated_id),
                source_inputs=[],
                work_dir=work_dir,
                output_dir=target_out,
                status="queued",
                stage=stage,
                logs=deque(maxlen=self._max_logs),
                known_secrets=known_secrets,
                options=options,
            )
            self._jobs[validated_id] = record
        else:
            record.output_dir, record.status, record.stage = target_out, "queued", stage
            record.error, record.active_run_id = None, None
            record.updated_at = _utc_now_iso()
            record.known_secrets = tuple(dict.fromkeys((*record.known_secrets, *known_secrets)))
            record.options = options
        lane = classify_job_lane(record.source_kind, record.options)
        record.lane = lane
        record.append_log(log_message)
        if lane == "light":
            self._light_queue.append(validated_id)
        else:
            self._heavy_queue.append(validated_id)
        self._ensure_worker_locked(lane)
        self._cond.notify_all()
        return record

    def _enqueue_extract_from_scan(
        self,
        *,
        validated_id: str,
        work_dir: Path,
        target_out: Path,
        keep_ids: list[str],
        roi_norm: list[float] | None,
        formats: list[ExportFormat] | None,
        known_secrets: tuple[str, ...],
        log_message: str,
        allow_paused_unwind: bool = False,
    ) -> None:
        with self._cond:
            opts = build_extract_from_scan_options(
                self._jobs.get(validated_id),
                keep_ids=keep_ids,
                roi_norm=roi_norm,
                formats=formats,
                default_formats=self._base_config.export.formats,
                default_lang=self._default_lang,
            )
            self._enqueue_existing_or_new_record_locked(
                validated_id=validated_id,
                work_dir=work_dir,
                target_out=target_out,
                stage="extracting",
                known_secrets=known_secrets,
                options=opts,
                log_message=log_message,
                allow_paused_unwind=allow_paused_unwind,
            )

    def _build_job_config(self, opts: dict[str, Any]) -> AppConfig:
        return build_job_config(self._base_config, opts)

    def _instantiate_pipeline(
        self,
        job_config: AppConfig,
        progress_cb: Callable[[str], None],
        cancel_token: CancelToken | None = None,
        job_id: str | None = None,
    ) -> Any:
        factory = self._pipeline_factory
        from video_scribe.web import privacy_views

        job_config = privacy_views.hydrate_job_config_privacy(self._work_root, job_id, job_config)
        privacy_kwargs = privacy_views.build_pipeline_privacy_kwargs(self._work_root, job_id)
        if factory is None:
            return VideoScribePipeline(
                job_config, work_root=self._work_root, progress=progress_cb, **privacy_kwargs
            )
        kwargs: dict[str, Any] = {}
        if _accepts_keyword(factory, "privacy_authorization"):
            kwargs.update(privacy_kwargs)
        if _accepts_keyword(factory, "work_root"):
            kwargs["work_root"] = self._work_root
        if _accepts_keyword(factory, "progress"):
            kwargs["progress"] = progress_cb
        if cancel_token is not None and _declares_keyword(factory, "cancel_token"):
            kwargs["cancel_token"] = cancel_token
        return factory(job_config, **kwargs)

    def _execute_job(
        self, record: StudioJobRecord, cancel_token: CancelToken | None = None
    ) -> None:
        job_config = self._build_job_config(record.options)
        record.append_log("Starting pipeline execution")
        pipeline = self._instantiate_pipeline(
            job_config, record.append_log, cancel_token=cancel_token, job_id=record.job_id
        )

        def _set_stage(stage: str) -> None:
            with self._lock:
                record.stage, record.updated_at = stage, _utc_now_iso()

        def _mark_awaiting_pick() -> None:
            with self._lock:
                record.status, record.stage, record.error = "awaiting_pick", "awaiting_pick", None
                record.updated_at = _utc_now_iso()

        execute_job_operation(
            pipeline,
            record,
            job_config,
            self._default_lang,
            _set_stage,
            _mark_awaiting_pick,
            cancel_token=cancel_token,
        )

    def _worker_loop(self, lane: JobLane = "heavy") -> None:
        queue = self._light_queue if lane == "light" else self._heavy_queue
        while True:
            with self._cond:
                job_id = pop_next_runnable_job_id(queue, self._jobs, self._running_job_ids)
                while job_id is None:
                    if self._stopping and not queue:
                        return
                    self._cond.wait(timeout=0.5)
                    job_id = pop_next_runnable_job_id(
                        queue, self._jobs, self._running_job_ids
                    )
                record = self._jobs[job_id]
                run_id, cancel_token = secrets.token_hex(8), CancelToken()
                self._running_job_ids.add(job_id)
                record.status, record.stage, record.active_run_id = "running", "init", run_id
                self._active_tokens[job_id] = (run_id, cancel_token)
                record.updated_at = _utc_now_iso()

            try:
                self._execute_job(record, cancel_token=cancel_token)
            except JobCancelledError as exc:
                handle_worker_cancelled(
                    record, run_id, exc, self._lock, reconcile_cancelled_manifest
                )
            except Exception as exc:
                handle_worker_failed(record, run_id, exc, self._lock)
            else:
                handle_worker_completed(
                    record, run_id, self._lock, reconcile_cancelled_manifest
                )
            finally:
                with self._cond:
                    self._running_job_ids.discard(job_id)
                    current = self._active_tokens.get(job_id)
                    if current is not None and current[0] == run_id:
                        self._active_tokens.pop(job_id, None)
                    if record.active_run_id == run_id:
                        record.active_run_id = None
                    self._cond.notify_all()

    @staticmethod
    def _format_frame_label(kf: KeyframeRecord, is_images: bool) -> str:
        return format_frame_label(kf, is_images)

    def get_job_frames(
        self, job_id: str, *, offset: int = 0, limit: int = 500
    ) -> dict[str, Any]:
        work_dir, _so, _eo = self.resolve_job_dirs(job_id)
        with self._lock:
            rec = self._jobs.get(work_dir.name)
            fmts_opt = rec.options.get("formats") if rec else None
        return build_job_frames_payload(
            self._work_root,
            self._output_root,
            job_id,
            default_batch_page=self._base_config.recognition.batch_size_page,
            default_batch_scroll=self._base_config.recognition.batch_size_scroll,
            default_formats=self._base_config.export.formats,
            job_formats=fmts_opt,
            offset=offset,
            limit=limit,
        )

    def resolve_frame_image(
        self, job_id: str, frame_id: str, *, width: int | None = None
    ) -> tuple[int, Path | None, str]:
        return resolve_frame_image_path(
            self._work_root, self._output_root, job_id, frame_id, width=width
        )

    @staticmethod
    def _err_resp(
        status: int, code: str, message_key: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {"ok": False, "code": code}
        if message_key is not None:
            payload["message_key"] = message_key
        return status, payload

    def confirm_extract(
        self, job_id: str, payload: dict[str, Any], *, idempotency_key: str
    ) -> tuple[int, dict[str, Any]]:
        err, clean_key, basis, req_ids, payload_hash = validate_confirm_extract_request(
            payload, idempotency_key
        )
        if err is not None:
            return err
        work_dir, studio_out, eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        if not work_dir.is_dir() or not (work_dir / "state.db").is_file():
            return self._err_resp(HTTPStatus.NOT_FOUND, "job_not_found")
        with self._idempotency_lock:
            prev = self._idempotency_records.get((validated_id, clean_key))
            if prev is not None:
                if prev[0] == payload_hash:
                    return HTTPStatus.ACCEPTED, dict(prev[1])
                return self._err_resp(HTTPStatus.CONFLICT, "idempotency_conflict", "err.generic")
        with self._lock:
            if self._is_job_busy_locked(validated_id):
                return self._err_resp(HTTPStatus.CONFLICT, "already_running", "err.generic")
        err, keep_ids, norm_roi, parsed_formats = validate_confirm_selection_and_formats(
            work_dir, basis, req_ids, payload.get("roi_norm"), payload.get("formats"),
            self._base_config.export.formats,
        )
        if err is not None:
            return err

        eff_rec = self._effective_recognition_config_for_check()
        if not recognition_is_configured(eff_rec):
            return self._err_resp(HTTPStatus.CONFLICT, "ai_not_ready", "cta.need.ai")

        total_batches = compute_confirm_total_batches(work_dir, eff_rec, len(keep_ids))
        target_out = eff_out if eff_out is not None else studio_out
        known_secrets = tuple(_collect_known_secrets(eff_rec.api_key))

        try:
            self._enqueue_extract_from_scan(
                validated_id=validated_id,
                work_dir=work_dir,
                target_out=target_out,
                keep_ids=keep_ids,
                roi_norm=norm_roi,
                formats=parsed_formats,
                known_secrets=known_secrets,
                log_message=f"Queued confirm-extract ({len(keep_ids)} frames, roi={norm_roi})",
            )
        except JobBusyError:
            return self._err_resp(HTTPStatus.CONFLICT, "already_running")
        except RuntimeError:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "server_shutting_down"}

        resp_payload = {
            "ok": True,
            "job_id": validated_id,
            "status": "extracting",
            "batch": {"i": 0, "n": total_batches},
        }
        with self._idempotency_lock:
            self._idempotency_records[(validated_id, clean_key)] = (
                payload_hash,
                dict(resp_payload),
            )
        return HTTPStatus.ACCEPTED, resp_payload

    def export_more(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Export payload must be a JSON object")
        work_dir, studio_out, eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        with self._cond:
            if self._stopping or self._stopped:
                raise RuntimeError("Server is shutting down")
            if self._is_job_busy_locked(validated_id):
                raise JobBusyError(f"Job {validated_id!r} is currently busy")
            self._running_job_ids.add(validated_id)
        try:
            if not work_dir.is_dir() or not (work_dir / "merged_document.json").is_file():
                raise RevisionNotFoundError(
                    f"No merged_document.json found for job {validated_id!r}"
                )

            parsed_formats = parse_export_formats_list(payload.get("formats"))
            pipeline = self._instantiate_pipeline(
                self._base_config, lambda _m: None, job_id=validated_id
            )
            pipeline.reexport_job(
                validated_id,
                work_dir=work_dir,
                output_dir=eff_out if eff_out is not None else studio_out,
                formats=parsed_formats,
                isolate_format_errors=True,
            )
            return {
                "ok": True,
                "job_id": validated_id,
                "artifacts": self.get_job_artifacts(validated_id)["artifacts"],
            }
        finally:
            with self._cond:
                self._running_job_ids.discard(validated_id)
                self._cond.notify_all()

    def get_job_artifacts(self, job_id: str) -> dict[str, Any]:
        return build_job_artifacts_payload(self._work_root, self._output_root, job_id)

    def _interrupt_job(
        self,
        job_id: str,
        *,
        status: str,
        reason: CancelReason,
        cancel_msg: str,
        log_msg: str | None,
        allowed_record_statuses: set[str],
        allowed_manifest_statuses: set[JobStatus],
        target_manifest_status: JobStatus,
    ) -> dict[str, Any]:
        work_dir, _so, _eo = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        token: CancelToken | None = None
        with self._lock:
            record = self._jobs.get(validated_id)
            if record is not None and record.status in allowed_record_statuses:
                record.status, record.stage, record.updated_at = status, status, _utc_now_iso()
                if log_msg:
                    record.append_log(log_msg)
            remove_all_from_queue(self._heavy_queue, validated_id)
            remove_all_from_queue(self._light_queue, validated_id)
            active = self._active_tokens.get(validated_id)
            if active is not None:
                token = active[1]
        if token is not None:
            token.cancel(reason=reason, message=cancel_msg)
        update_manifest_for_control(
            work_dir,
            allowed_statuses=allowed_manifest_statuses,
            target_status=target_manifest_status,
        )
        return {"ok": True, "job_id": validated_id, "status": status}

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        return self._interrupt_job(
            job_id,
            status="cancelled",
            reason="cancelled",
            cancel_msg="Cancelled by user",
            log_msg=None,
            allowed_record_statuses={"queued", "awaiting_pick", "paused", "running"},
            allowed_manifest_statuses={
                JobStatus.PENDING, JobStatus.AWAITING_PICK, JobStatus.PAUSED, JobStatus.RUNNING
            },
            target_manifest_status=JobStatus.CANCELLED,
        )

    def pause_job(self, job_id: str) -> dict[str, Any]:
        return self._interrupt_job(
            job_id,
            status="paused",
            reason="paused",
            cancel_msg="Paused by user",
            log_msg="Job paused by user",
            allowed_record_statuses={"queued", "running"},
            allowed_manifest_statuses={
                JobStatus.PENDING, JobStatus.RUNNING, JobStatus.AWAITING_PICK
            },
            target_manifest_status=JobStatus.PAUSED,
        )

    def resume_job(self, job_id: str) -> tuple[int, dict[str, Any]]:
        work_dir, studio_out, eff_out = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        if not work_dir.is_dir() or not (work_dir / "state.db").is_file():
            return self._err_resp(HTTPStatus.NOT_FOUND, "job_not_found", "err.generic")
        eff_rec = self._effective_recognition_config_for_check()
        if not recognition_is_configured(eff_rec):
            return self._err_resp(HTTPStatus.CONFLICT, "ai_not_ready", "cta.need.ai")

        err, keep_ids, roi_norm = prepare_resume_selection(work_dir)
        if err is not None:
            return err

        target_out = eff_out if eff_out is not None else studio_out
        known_secrets = tuple(_collect_known_secrets(eff_rec.api_key))
        try:
            self._enqueue_extract_from_scan(
                validated_id=validated_id,
                work_dir=work_dir,
                target_out=target_out,
                keep_ids=keep_ids,
                roi_norm=roi_norm,
                formats=None,
                known_secrets=known_secrets,
                log_message=f"Resumed job from cache ({len(keep_ids)} frames)",
                allow_paused_unwind=True,
            )
        except JobBusyError:
            return self._err_resp(HTTPStatus.CONFLICT, "already_running")
        except RuntimeError:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "server_shutting_down"}
        return HTTPStatus.ACCEPTED, {"ok": True, "job_id": validated_id, "status": "extracting"}

    def rescan_job(
        self, job_id: str, payload: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        work_dir, _so, _eo = self.resolve_job_dirs(job_id)
        validated_id = work_dir.name
        if not work_dir.is_dir() or not (work_dir / "state.db").is_file():
            return self._err_resp(HTTPStatus.NOT_FOUND, "job_not_found", "err.generic")
        err, norm_roi = parse_optional_rescan_roi(payload)
        if err is not None:
            return err

        with self._cond:
            if self._stopping or self._stopped:
                return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "server_shutting_down"}
            if self._is_job_busy_locked(validated_id):
                return self._err_resp(HTTPStatus.CONFLICT, "already_running")
            record = self._jobs.get(validated_id)
            apply_rescan_roi_selection(work_dir, norm_roi)
            if record is not None:
                record.status, record.stage, record.error = (
                    "awaiting_pick",
                    "awaiting_pick",
                    None,
                )
                record.updated_at = _utc_now_iso()
                record.append_log("Updated ROI selection for frame picker")
        return HTTPStatus.ACCEPTED, {
            "ok": True,
            "job_id": validated_id,
            "status": "awaiting_pick",
            "roi_norm": list(norm_roi) if norm_roi is not None else [0.0, 0.0, 1.0, 1.0],
        }
