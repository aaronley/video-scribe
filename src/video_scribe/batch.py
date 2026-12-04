"""Multi-video and multi-photo collection batch extraction, merging, and provenance."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from video_scribe.batch_merge import (
    COLLECTION_PROVENANCE_SCHEMA,
    SUPPORTED_VIDEO_EXTENSIONS,
    BatchSourceItem,
    BatchSourceKind,
    CompletedSourceEntry,
    _ascii_slug,
    _compute_source_fingerprint,
    _derive_chapter_title,
    _direct_images_in,
    _direct_videos_in,
    _is_excluded_dir,
    _is_safe_file_under,
    _make_child_job_id,
    _offset_footnote_markers,
    _resolve_child_figure_asset,
    _shift_provenance,
    discover_batch_items,
    load_stitch_decisions,
    merge_collection_documents,
)
from video_scribe.cancellation import CancelToken, JobCancelledError, raise_if_cancelled
from video_scribe.config import AppConfig
from video_scribe.export import ReportArtifact, export_document, export_inspection_report
from video_scribe.ingest.images import (
    IMAGE_SEQUENCE_CODEC,
    ImageSortMode,
    resolve_image_motion_mode,
)
from video_scribe.ingest.subtitles import (
    AudioTranscriberFn,
    align_subtitles_to_document,
    discover_sidecar_subtitles,
    load_subtitles,
    redact_secrets,
    transcribe_video_audio,
)
from video_scribe.privacy.batch_privacy import (
    is_child_privacy_reuse_valid,
    resolve_child_authorization,
    sanitize_collection_warnings,
)
from video_scribe.privacy.models import PrivacyError, PrivacyPolicyError
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.subtitle_privacy import sanitize_subtitle_cues
from video_scribe.recognition.batcher import compute_recognition_cache_fingerprint
from video_scribe.schemas.document_ir import MergedDocument
from video_scribe.schemas.export import ExportFormat, ExportOptions, ExportResult
from video_scribe.schemas.pipeline import JobStatus, StitchDecision
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    PrivacyDecision,
    SourceClassification,
)
from video_scribe.schemas.video import KeyframeRecord, MotionMode
from video_scribe.state.store import JobStore

if TYPE_CHECKING:
    from video_scribe.pipeline import VideoScribePipeline

__all__ = [
    "COLLECTION_MANIFEST_SCHEMA",
    "COLLECTION_PROVENANCE_SCHEMA",
    "SUPPORTED_VIDEO_EXTENSIONS",
    "BatchCollectionResult",
    "BatchItemState",
    "BatchItemStatus",
    "BatchSourceItem",
    "BatchSourceKind",
    "CompletedSourceEntry",
    "_ascii_slug",
    "_compute_source_fingerprint",
    "_derive_chapter_title",
    "_direct_images_in",
    "_direct_videos_in",
    "_is_excluded_dir",
    "_is_safe_file_under",
    "_make_child_job_id",
    "_offset_footnote_markers",
    "_resolve_child_figure_asset",
    "_shift_provenance",
    "discover_batch_items",
    "load_stitch_decisions",
    "merge_collection_documents",
    "run_batch_collection",
]

COLLECTION_MANIFEST_SCHEMA = "video-scribe-collection-manifest/1.0"
BatchItemStatus = Literal["pending", "running", "done", "failed"]


@dataclass(slots=True)
class BatchItemState:
    """Persisted queue state for one item in ``batch_manifest.json``."""

    item_id: str
    child_job_id: str
    index: int
    kind: BatchSourceKind
    rel_path: str
    source_path: str
    chapter_title: str
    source_fingerprint: str
    extract_options_fingerprint: str
    status: BatchItemStatus = "pending"
    keyframe_count: int = 0
    block_count: int = 0
    warning_count: int = 0
    subtitle_footnotes_added: int = 0
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "child_job_id": self.child_job_id,
            "index": self.index,
            "kind": self.kind,
            "rel_path": self.rel_path,
            "source_path": self.source_path,
            "chapter_title": self.chapter_title,
            "source_fingerprint": self.source_fingerprint,
            "extract_options_fingerprint": self.extract_options_fingerprint,
            "status": self.status,
            "keyframe_count": self.keyframe_count,
            "block_count": self.block_count,
            "warning_count": self.warning_count,
            "subtitle_footnotes_added": self.subtitle_footnotes_added,
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BatchItemState:
        status_raw = str(raw.get("status") or "pending")
        status: BatchItemStatus = (
            status_raw if status_raw in {"pending", "running", "done", "failed"} else "pending"  # type: ignore[assignment]
        )
        kind_raw = str(raw.get("kind") or "video")
        kind: BatchSourceKind = (
            kind_raw if kind_raw in {"video", "image_dir", "image_files"} else "video"  # type: ignore[assignment]
        )
        return cls(
            item_id=str(raw.get("item_id") or ""),
            child_job_id=str(raw.get("child_job_id") or ""),
            index=int(raw.get("index") or 0),
            kind=kind,
            rel_path=str(raw.get("rel_path") or ""),
            source_path=str(raw.get("source_path") or ""),
            chapter_title=str(raw.get("chapter_title") or ""),
            source_fingerprint=str(raw.get("source_fingerprint") or ""),
            extract_options_fingerprint=str(raw.get("extract_options_fingerprint") or ""),
            status=status,
            keyframe_count=int(raw.get("keyframe_count") or 0),
            block_count=int(raw.get("block_count") or 0),
            warning_count=int(raw.get("warning_count") or 0),
            subtitle_footnotes_added=int(raw.get("subtitle_footnotes_added") or 0),
            error_message=str(raw.get("error_message") or ""),
        )


@dataclass(slots=True)
class BatchCollectionResult:
    """Aggregate outcome of ``VideoScribePipeline.batch_extract``."""

    collection_id: str
    title: str
    root_dir: Path
    work_dir: Path
    output_dir: Path
    manifest_path: Path
    provenance_path: Path
    items: list[BatchItemState]
    document: MergedDocument
    export_result: ExportResult
    report_artifact: ReportArtifact | None = None
    warnings: list[str] = field(default_factory=list)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{id(payload)}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def _compute_extract_options_fingerprint(
    kind: BatchSourceKind,
    *,
    mode: MotionMode,
    sort_mode: ImageSortMode,
    child_config: AppConfig,
) -> str:
    if kind == "video":
        payload: list[Any] = ["video", mode.value, child_config.ingest.photo_enhance]
    else:
        payload = [
            kind,
            resolve_image_motion_mode(mode).value,
            sort_mode,
            bool(child_config.ingest.photo_dedup_burst),
            child_config.ingest.photo_dewarp,
            child_config.ingest.photo_enhance,
        ]
    # Recognition model/prompt/image/anchor parameters invalidate done items too,
    # so switching models re-runs children instead of silently skipping them.
    payload.append(compute_recognition_cache_fingerprint(child_config.recognition))
    payload.append(
        {
            "privacy_enabled": bool(child_config.privacy.enabled),
            "privacy_mode": child_config.privacy.mode.value,
            "privacy_policy_fingerprint": (
                PrivacyPolicyEngine(child_config.privacy).policy_fingerprint
                if child_config.privacy.enabled
                else ""
            ),
        }
    )
    return hashlib.sha256(json.dumps(payload).encode("utf-8")).hexdigest()


def _plain_collection_id(value: str) -> str:
    name = value.strip()
    if not name or name in {".", ".."} or any(c in name for c in ("/", "\\", "\x00")):
        raise ValueError(f"Unsafe collection id {value!r}: must be a plain directory name")
    if Path(name).anchor or Path(name).is_absolute():
        raise ValueError(f"Unsafe collection id {value!r}: must be a plain directory name")
    return name


def _batch_privacy_gateway(
    parent_pipeline: VideoScribePipeline,
    store: JobStore,
    cancel_token: CancelToken | None,
) -> Any | None:
    gateway = getattr(parent_pipeline, "privacy_gateway", None)
    if gateway is not None:
        return gateway
    config = parent_pipeline.config.privacy
    if not config.enabled:
        return None
    from video_scribe.privacy.gateway import PrivacyGateway

    return PrivacyGateway(
        store=store,
        policy_engine=PrivacyPolicyEngine(config),
        config=config,
        cancel_token=cancel_token,
    )


def run_batch_collection(
    parent_pipeline: VideoScribePipeline,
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
    source_authorizations: Mapping[str, AuthorizationRecord] | None = None,
    progress: Callable[[str], None] | None = None,
    cancel_token: CancelToken | None = None,
) -> BatchCollectionResult:
    """Execute resumable mixed-source batch extraction, merging, and unified export."""
    from video_scribe.pipeline import PipelineError, VideoScribePipeline, _accepts_keyword

    notify = progress or (lambda _msg: None)
    sub_mode = subtitles.strip().lower()
    if sub_mode not in {"off", "auto"}:
        raise PipelineError(f"Invalid subtitles mode {subtitles!r}; expected 'off' or 'auto'")
    subtitles_enabled = sub_mode == "auto" or bool(asr_model) or transcriber_fn is not None

    root_path = Path(input_dir)
    if not root_path.exists():
        raise PipelineError(f"Batch input directory not found: {root_path}")
    if not root_path.is_dir():
        raise PipelineError(f"Batch input path must be a directory: {root_path}")
    root_resolved = root_path.resolve()

    resolved_title = (title or "").strip() or _derive_chapter_title(root_resolved.name)
    if collection_id is not None:
        try:
            resolved_collection_id = _plain_collection_id(collection_id)
        except ValueError as exc:
            raise PipelineError(str(exc)) from exc
    elif work_dir is not None:
        try:
            resolved_collection_id = _plain_collection_id(Path(work_dir).name)
        except ValueError as exc:
            raise PipelineError(str(exc)) from exc
    else:
        slug = _ascii_slug(root_resolved.name, max_len=24)
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        resolved_collection_id = f"batch_{slug}_{stamp}"

    collection_work_dir = (
        Path(work_dir)
        if work_dir is not None
        else parent_pipeline.work_root / resolved_collection_id
    )
    collection_output_dir = (
        Path(output_dir) if output_dir is not None else collection_work_dir / "output"
    )
    manifest_path = collection_work_dir / "batch_manifest.json"
    child_work_root = collection_work_dir / "items"

    # Load and validate existing batch manifest on resume.
    prior_by_child_id: dict[str, BatchItemState] = {}
    prior_by_rel_kind: dict[tuple[str, str], BatchItemState] = {}
    if manifest_path.is_file():
        try:
            existing_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PipelineError(f"Corrupt batch manifest {manifest_path}: {exc}") from exc
        if isinstance(existing_raw, dict):
            existing_root = existing_raw.get("root_dir")
            if existing_root:
                try:
                    existing_resolved = Path(str(existing_root)).resolve()
                except OSError:
                    existing_resolved = Path(str(existing_root))
                if os.path.normcase(str(existing_resolved)) != os.path.normcase(
                    str(root_resolved)
                ):
                    raise PipelineError(
                        f"Work directory {collection_work_dir} belongs to a different "
                        f"collection root ({existing_root}); choose a new --job-id/--work-dir"
                    )
            for raw_item in existing_raw.get("items", []):
                if isinstance(raw_item, dict):
                    st = BatchItemState.from_dict(raw_item)
                    if st.child_job_id:
                        prior_by_child_id[st.child_job_id] = st
                    if st.rel_path:
                        prior_by_rel_kind[(st.rel_path, st.kind)] = st

    try:
        items = discover_batch_items(
            root_resolved,
            recursive=recursive,
            exclude_dirs=[collection_work_dir, collection_output_dir],
        )
    except (FileNotFoundError, ValueError) as exc:
        raise PipelineError(str(exc)) from exc

    # Build child pipeline config propagating overrides without redundant child exports.
    child_config = parent_pipeline.config.model_copy(deep=True)
    if photo_enhance is not None:
        child_config.ingest.photo_enhance = photo_enhance  # type: ignore[assignment]
        child_config.recognition.photo_enhance = photo_enhance  # type: ignore[assignment]
        child_config.export.photo_enhance = photo_enhance  # type: ignore[assignment]
    if dedup_burst is not None:
        child_config.ingest.photo_dedup_burst = bool(dedup_burst)
    if dewarp is not None:
        child_config.ingest.photo_dewarp = dewarp  # type: ignore[assignment]
    child_config.export.formats = [ExportFormat.JSON_IR]
    child_config.export.include_provenance_json = False

    parent_privacy_auth = getattr(parent_pipeline, "privacy_authorization", None)
    privacy_enabled = bool(parent_pipeline.config.privacy.enabled)

    def _child_pipeline_for(
        authorization: AuthorizationRecord | None,
    ) -> VideoScribePipeline:
        # A fresh pipeline per item so child privacy authorization is never
        # mutated/shared across sources (P0-6).
        return VideoScribePipeline(
            child_config,
            work_root=child_work_root,
            recognizer=parent_pipeline.recognizer,
            detector_factory=parent_pipeline.detector_factory,
            stitcher_factory=parent_pipeline.stitcher_factory,
            progress=notify,
            privacy_authorization=authorization,
        )

    effective_rec = parent_pipeline._effective_recognition_config()
    effective_asr_base_url = (asr_base_url or effective_rec.base_url).strip()
    effective_asr_key = (
        asr_api_key
        if asr_api_key is not None
        else (
            effective_rec.api_key
            or os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", "")
            or os.environ.get("OPENAI_API_KEY", "")
        )
    ).strip()
    secrets_to_redact = [
        effective_rec.api_key,
        effective_asr_key,
        os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", ""),
        os.environ.get("OPENAI_API_KEY", ""),
    ]

    item_states: list[BatchItemState] = []
    for item in items:
        opts_fp = _compute_extract_options_fingerprint(
            item.kind, mode=mode, sort_mode=sort_mode, child_config=child_config
        )
        prior = prior_by_child_id.get(item.child_job_id) or prior_by_rel_kind.get(
            (item.rel_path, item.kind)
        )
        reuse_done = (
            prior is not None
            and prior.status == "done"
            and prior.source_fingerprint == item.source_fingerprint
            and prior.extract_options_fingerprint == opts_fp
        )
        state = BatchItemState(
            item_id=item.item_id,
            child_job_id=item.child_job_id,
            index=item.index,
            kind=item.kind,
            rel_path=item.rel_path,
            source_path=str(item.source_path),
            chapter_title=item.chapter_title,
            source_fingerprint=item.source_fingerprint,
            extract_options_fingerprint=opts_fp,
            status="done" if reuse_done else "pending",
            keyframe_count=prior.keyframe_count if reuse_done and prior else 0,
            block_count=prior.block_count if reuse_done and prior else 0,
            warning_count=prior.warning_count if reuse_done and prior else 0,
        )
        item_states.append(state)

    def _save_manifest(collection_status: str = "running") -> None:
        _atomic_write_json(
            manifest_path,
            {
                "schema_version": COLLECTION_MANIFEST_SCHEMA,
                "collection_id": resolved_collection_id,
                "title": resolved_title,
                "root_dir": str(root_resolved),
                "output_dir": str(collection_output_dir),
                "status": collection_status,
                "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "items": [st.to_dict() for st in item_states],
            },
        )

    def _check_cancel() -> None:
        try:
            raise_if_cancelled(cancel_token)
        except JobCancelledError as exc:
            _save_manifest("paused" if exc.reason == "paused" else "cancelled")
            raise

    collection_work_dir.mkdir(parents=True, exist_ok=True)
    child_work_root.mkdir(parents=True, exist_ok=True)
    _save_manifest("running")

    completed_entries: list[CompletedSourceEntry] = []
    collection_warnings: list[str] = []

    for item, state in zip(items, item_states, strict=True):
        try:
            raise_if_cancelled(cancel_token)
        except JobCancelledError as exc:
            _save_manifest("paused" if exc.reason == "paused" else "cancelled")
            raise
        child_dir = child_work_root / item.child_job_id
        child_db = child_dir / "state.db"
        child_out = child_dir / "output"
        prior = prior_by_child_id.get(item.child_job_id) or prior_by_rel_kind.get(
            (item.rel_path, item.kind)
        )

        doc: MergedDocument | None = None
        keyframes: list[KeyframeRecord] = []
        decisions: list[StitchDecision] = []
        child_assets_dir: Path | None = None
        video_duration_sec: float | None = None

        item_authorization = resolve_child_authorization(
            source_authorizations, item, parent_privacy_auth
        )
        privacy_reuse_invalid = (
            privacy_enabled
            and child_db.is_file()
            and not is_child_privacy_reuse_valid(
                child_dir,
                item.child_job_id,
                parent_pipeline.config.privacy,
                item_authorization,
            )
        )

        # Fast-path resume skip: reload already completed item without re-calling VLM/FFmpeg.
        if state.status == "done" and child_db.is_file() and not privacy_reuse_invalid:
            store = JobStore(child_dir)
            child_manifest = store.load_manifest()
            cached_doc = store.load_merged_document()
            if (
                child_manifest is not None
                and child_manifest.status == JobStatus.COMPLETED
                and cached_doc is not None
            ):
                notify(
                    f"[batch {item.index + 1}/{len(items)}] Skipping completed "
                    f"{item.chapter_title} ({item.child_job_id})"
                )
                doc = cached_doc
                keyframes = store.load_keyframes()
                decisions = load_stitch_decisions(child_dir)
                child_assets_dir = store.assets_dir if store.assets_dir.is_dir() else None
                video_duration_sec = float(child_manifest.video_meta.duration_sec)

        if doc is None:
            # Check stale child directory before running extraction/resume.
            if child_dir.exists():
                stale = False
                if prior is not None and (
                    prior.source_fingerprint != item.source_fingerprint
                    or prior.extract_options_fingerprint != state.extract_options_fingerprint
                ):
                    stale = True
                elif child_db.is_file():
                    existing_store = JobStore(child_dir)
                    cm = existing_store.load_manifest()
                    if cm is None:
                        stale = True
                    elif item.kind == "video" and cm.video_meta.codec == IMAGE_SEQUENCE_CODEC:
                        stale = True
                    elif item.kind != "video" and cm.video_meta.codec != IMAGE_SEQUENCE_CODEC:
                        stale = True
                if stale or privacy_reuse_invalid:
                    shutil.rmtree(child_dir)

            item_pipeline = _child_pipeline_for(item_authorization)
            state.status = "running"
            state.error_message = ""
            _save_manifest("running")
            notify(
                f"[batch {item.index + 1}/{len(items)}] Extracting {item.kind}: "
                f"{item.chapter_title} ({item.rel_path})"
            )
            try:
                if item.kind == "video":
                    try:
                        res = item_pipeline.extract(
                            item.source_path,
                            job_id=item.child_job_id,
                            mode=mode,
                            output_dir=child_out,
                            photo_enhance=photo_enhance,
                            **(
                                {"cancel_token": cancel_token}
                                if _accepts_keyword(
                                    item_pipeline.extract, "cancel_token"
                                )
                                else {}
                            ),
                        )
                    except PipelineError as exc:
                        if "sha256_head" in str(exc) or "different video" in str(exc):
                            shutil.rmtree(child_dir, ignore_errors=True)
                            res = item_pipeline.extract(
                                item.source_path,
                                job_id=item.child_job_id,
                                mode=mode,
                                output_dir=child_out,
                                photo_enhance=photo_enhance,
                                **(
                                    {"cancel_token": cancel_token}
                                    if _accepts_keyword(
                                        item_pipeline.extract, "cancel_token"
                                    )
                                    else {}
                                ),
                            )
                        else:
                            raise
                else:
                    try:
                        res = item_pipeline.extract_images(
                            item.input_paths,
                            job_id=item.child_job_id,
                            mode=mode,
                            sort_mode=sort_mode,
                            recursive=False,
                            output_dir=child_out,
                            photo_enhance=photo_enhance,
                            dedup_burst=dedup_burst,
                            dewarp=dewarp,
                            **(
                                {"cancel_token": cancel_token}
                                if _accepts_keyword(
                                    item_pipeline.extract_images, "cancel_token"
                                )
                                else {}
                            ),
                        )
                    except PipelineError as exc:
                        if "sha256_head" in str(exc) or "different image" in str(exc):
                            shutil.rmtree(child_dir, ignore_errors=True)
                            res = item_pipeline.extract_images(
                                item.input_paths,
                                job_id=item.child_job_id,
                                mode=mode,
                                sort_mode=sort_mode,
                                recursive=False,
                                output_dir=child_out,
                                photo_enhance=photo_enhance,
                                dedup_burst=dedup_burst,
                                dewarp=dewarp,
                                **(
                                    {"cancel_token": cancel_token}
                                    if _accepts_keyword(
                                        item_pipeline.extract_images, "cancel_token"
                                    )
                                    else {}
                                ),
                            )
                        else:
                            raise

                doc = res.document
                keyframes = list(res.keyframes)
                decisions = load_stitch_decisions(res.work_dir)
                assets_candidate = res.work_dir / "assets"
                child_assets_dir = assets_candidate if assets_candidate.is_dir() else None
                video_duration_sec = float(res.manifest.video_meta.duration_sec)
                state.status = "done"
                state.keyframe_count = len(keyframes)
                state.block_count = len(doc.blocks)
                state.warning_count = len(doc.warnings)
                _save_manifest("running")
            except JobCancelledError as exc:
                state.status = "paused" if exc.reason == "paused" else "cancelled"
                state.error_message = f"{exc.__class__.__name__}: {exc}"[:2000]
                _save_manifest("paused" if exc.reason == "paused" else "cancelled")
                raise
            except Exception as exc:
                safe_err = redact_secrets(f"{exc.__class__.__name__}: {exc}", secrets_to_redact)[
                    :2000
                ]
                state.status = "failed"
                state.error_message = safe_err
                _save_manifest("failed" if not continue_on_error else "running")
                if not continue_on_error:
                    raise
                collection_warnings.append(
                    f"[{item.chapter_title}] Failed ({item.rel_path}): {safe_err}"
                )
                continue

        # Optional in-memory subtitle/ASR footnote alignment for video sources ONLY.
        aligned_doc = doc
        state.subtitle_footnotes_added = 0
        if item.kind == "video" and subtitles_enabled:
            try:
                cues = []
                sidecar = discover_sidecar_subtitles(item.source_path)
                if sidecar is not None and not asr_force:
                    cues = load_subtitles(sidecar)
                elif asr_model or transcriber_fn is not None:
                    asr_store = JobStore(child_dir)
                    cues, _cached = transcribe_video_audio(
                        item.source_path,
                        cache_dir=child_dir,
                        base_url=effective_asr_base_url,
                        api_key=effective_asr_key,
                        model=asr_model or "whisper-1",
                        language=asr_language,
                        timeout_sec=parent_pipeline.config.recognition.request_timeout_sec,
                        transcriber_fn=transcriber_fn,
                        privacy_config=parent_pipeline.config.privacy,
                        privacy_gateway=_batch_privacy_gateway(
                            parent_pipeline, asr_store, cancel_token
                        ),
                        privacy_authorization=item_authorization,
                        cancel_token=cancel_token,
                    )
                if cues and privacy_enabled:
                    sanitized = sanitize_subtitle_cues(
                        cues,
                        privacy_config=parent_pipeline.config.privacy,
                        job_id=item.child_job_id,
                        source_id=item.item_id,
                        source_classification=SourceClassification.UNKNOWN,
                        authorization=item_authorization,
                    )
                    if sanitized.decision != PrivacyDecision.ALLOW:
                        if not continue_on_error:
                            raise PrivacyPolicyError(
                                "Subtitle/ASR cues rejected by Privacy Shield",
                                reason_codes=sanitized.reason_codes,
                                decision=sanitized.decision,
                            )
                        cues = []
                        collection_warnings.append(
                            f"[{item.chapter_title}] Subtitle/ASR skipped by Privacy "
                            f"Shield ({sanitized.decision.value})"
                        )
                    else:
                        cues = list(sanitized.cues)
                if cues:
                    aligned_doc, added = align_subtitles_to_document(
                        doc,
                        cues,
                        video_duration_sec=video_duration_sec,
                    )
                    state.subtitle_footnotes_added = added
                    state.block_count = len(aligned_doc.blocks)
            except JobCancelledError:
                raise
            except PrivacyError:
                raise
            except Exception as exc:
                safe_warn = redact_secrets(f"{exc.__class__.__name__}: {exc}", secrets_to_redact)
                collection_warnings.append(
                    f"[{item.chapter_title}] Subtitle/ASR alignment skipped: {safe_warn}"
                )

        completed_entries.append(
            CompletedSourceEntry(
                item=item,
                child_job_id=item.child_job_id,
                document=aligned_doc,
                keyframes=keyframes,
                decisions=decisions,
                child_assets_dir=child_assets_dir,
            )
        )

    if not completed_entries:
        _save_manifest("failed")
        raise PipelineError(
            f"All {len(items)} items in collection {resolved_collection_id!r} failed"
        )

    try:
        _check_cancel()
        merged_assets_dir = collection_work_dir / "assets"
        merged_doc, merged_keyframes, merged_decisions, provenance_payload = (
            merge_collection_documents(
                collection_id=resolved_collection_id,
                title=resolved_title,
                root_dir=root_resolved,
                entries=completed_entries,
                merged_assets_dir=merged_assets_dir,
            )
        )
        if collection_warnings:
            merged_doc.warnings.extend(collection_warnings)
        if (
            merged_doc.privacy_view is not None
            and merged_doc.privacy_view.view_kind == "sanitized"
        ):
            merged_doc.warnings = sanitize_collection_warnings(
                merged_doc.warnings, completed_entries, root_dir=root_resolved
            )

        effective_export = (
            export_options if export_options is not None else parent_pipeline.config.export
        )
        _check_cancel()
        export_result = export_document(
            merged_doc,
            collection_output_dir,
            effective_export,
            source_assets_dir=merged_assets_dir,
            include_toc=include_toc,
            cancel_token=cancel_token,
        )
    except JobCancelledError as exc:
        _save_manifest("paused" if exc.reason == "paused" else "cancelled")
        raise

    _check_cancel()
    provenance_path = collection_output_dir / "collection_provenance.json"
    _atomic_write_json(provenance_path, provenance_payload)

    report_artifact: ReportArtifact | None = None
    if generate_report:
        _check_cancel()
        report_artifact = export_inspection_report(
            merged_doc,
            collection_output_dir,
            keyframes=merged_keyframes,
            stitch_decisions=merged_decisions,
            source_assets_dir=merged_assets_dir,
            locale=report_locale,
        )

    _check_cancel()
    _save_manifest("completed")
    return BatchCollectionResult(
        collection_id=resolved_collection_id,
        title=resolved_title,
        root_dir=root_resolved,
        work_dir=collection_work_dir,
        output_dir=collection_output_dir,
        manifest_path=manifest_path,
        provenance_path=provenance_path,
        items=item_states,
        document=merged_doc,
        export_result=export_result,
        report_artifact=report_artifact,
        warnings=list(merged_doc.warnings),
    )
