"""Shared pipeline exceptions, result dataclasses, path/ROI helpers, and host protocol."""

from __future__ import annotations

import inspect
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Protocol

from video_scribe.cancellation import CancelToken
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.export import ReportArtifact
from video_scribe.ingest.extractor import RoiDetectorFn
from video_scribe.privacy.engine import FramePrepareInput
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.models import (
    ManualRedactionBox,
    PreparedFrameArtifact,
    PrivacyContext,
    PrivacyDecision,
    PrivacyPolicyError,
)
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.schemas.document_ir import BatchRecognitionResult, MergedDocument
from video_scribe.schemas.export import ExportOptions, ExportResult
from video_scribe.schemas.pipeline import JobManifest, StageName
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
)
from video_scribe.schemas.video import KeyframeRecord, VideoMeta
from video_scribe.state.store import JobStore

if TYPE_CHECKING:
    from video_scribe.ingest.enhance import EnhanceMode
    from video_scribe.recognition.openai_vlm import SyncOpenAIBoundaryArbiter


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


def _roi_equal(
    a: Sequence[float] | None, b: Sequence[float] | None, tol: float = 1e-5
) -> bool:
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


def resolve_work_dir(
    work_root: Path, job_id: str | None, work_dir: Path | None
) -> Path:
    if work_dir is not None:
        return Path(work_dir)
    if job_id is None:
        raise PipelineError("Provide a job id (positional) or an explicit --work-dir")
    return work_root / job_id


def resolve_existing_job_dir(
    work_root: Path,
    job_id: str | None,
    work_dir: Path | None,
    inferred_job_id: str | None = None,
) -> Path:
    """Resolve a revision target without ever creating a stray job dir."""
    resolved_root = Path(work_root).resolve()
    contained = False
    if job_id is not None:
        candidate = resolved_root / _plain_job_dir_name(job_id)
        contained = True
    elif work_dir is not None:
        candidate = Path(work_dir)
    elif inferred_job_id is not None:
        candidate = resolved_root / _plain_job_dir_name(inferred_job_id)
        contained = True
    else:
        raise PipelineError(
            "Provide a job id (positional), an explicit --work-dir, or a "
            "--review/--apply-patch file that names its job"
        )
    resolved = candidate.resolve()
    if contained and not resolved.is_relative_to(resolved_root):
        raise PipelineError(
            f"Job directory {resolved} escapes the work root {resolved_root}"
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


def require_revisable_stage(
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


def require_merged_document(store: JobStore) -> MergedDocument:
    document = store.load_merged_document()
    if document is None:
        raise PipelineError(
            f"No merged document found in {store.work_dir}; run extract/resume first"
        )
    return document


def write_stitch_decisions(store: JobStore, decisions: list[Any]) -> None:
    serialized = [
        decision.model_dump(mode="json") if hasattr(decision, "model_dump") else decision
        for decision in decisions
    ]
    _write_json_atomic(store.work_dir / "stitch_decisions.json", serialized)


def record_export_artifacts(
    work_dir: Path, export_result: ExportResult, *, merge_existing: bool = False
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


class PipelineHost(Protocol):
    """Protocol implemented by ``VideoScribePipeline`` for coordinator modules."""

    config: AppConfig
    work_root: Path
    recognizer: RecognizerBackend | None
    detector_factory: Callable[..., Any] | None
    roi_detector: RoiDetectorFn | None
    stitcher_factory: Callable[..., Any] | None
    privacy_authorization: Any
    _progress: Callable[[str], None]
    _active_arbiter: SyncOpenAIBoundaryArbiter | None

    @staticmethod
    def _image_keyframes_intact(
        keyframes: Sequence[KeyframeRecord], work_dir: Path
    ) -> bool: ...

    def _validate_image_sequence_ready(
        self, store: JobStore, manifest: JobManifest
    ) -> list[KeyframeRecord]: ...

    def _ensure_keyframes(
        self,
        store: JobStore,
        manifest: JobManifest,
        video_path: Path,
        *,
        cancel_token: CancelToken | None = None,
    ) -> tuple[list[KeyframeRecord], JobManifest]: ...

    @staticmethod
    def _effective_keyframes_for_roi(
        store: JobStore,
        keyframes: Sequence[KeyframeRecord],
        roi_norm: Sequence[float],
    ) -> list[KeyframeRecord]: ...

    def _resolve_work_dir(self, job_id: str | None, work_dir: Path | None) -> Path: ...
    def _resolve_existing_job_dir(
        self,
        job_id: str | None,
        work_dir: Path | None,
        inferred_job_id: str | None = None,
    ) -> Path: ...
    def _effective_recognition_config(self) -> RecognitionConfig: ...
    def _build_recognizer(
        self, *, photo_enhance: str | None = None, **privacy_kwargs: Any
    ) -> RecognizerBackend: ...
    def _build_stitcher(
        self,
        *,
        allow_llm_arbiter: bool = True,
        cancel_token: CancelToken | None = None,
        **privacy_kwargs: Any,
    ) -> Any: ...
    def _write_stitch_decisions(self, store: JobStore, decisions: list[Any]) -> None: ...
    def _record_export_artifacts(
        self,
        work_dir: Path,
        export_result: ExportResult,
        *,
        merge_existing: bool = False,
    ) -> None: ...
    def generate_report(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        embed_keyframes: bool = False,
        report_filename: str = "inspection_report.html",
        locale: str = "zh",
    ) -> ReportArtifact: ...

    @staticmethod
    def _recrop_figures_for_export(
        document: MergedDocument,
        keyframes: list[KeyframeRecord],
        work_dir: Path,
        staging_dir: Path,
        mode: EnhanceMode,
    ) -> int: ...

    @staticmethod
    def _load_batches(source: Path) -> list[BatchRecognitionResult]: ...

    @staticmethod
    def _validate_batches(
        batches: list[BatchRecognitionResult], keyframe_ids: set[str]
    ) -> list[BatchRecognitionResult]: ...

    @staticmethod
    def _require_revisable_stage(
        manifest: JobManifest | None, work_dir: Path
    ) -> JobManifest: ...

    @staticmethod
    def _require_merged_document(store: JobStore) -> MergedDocument: ...

    def _resolve_review_input(
        self,
        review_path: str | Path | None,
        job_id: str | None,
        work_dir: Path | None,
    ) -> tuple[Path, Path | None]: ...

    def _apply_patch_and_cascade(
        self,
        *,
        patch: Any,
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
    ) -> RevisionApplyResult: ...

@dataclass(slots=True)
class _PrivacyRuntime:
    """Per-job privacy objects shared between recognition and stitching."""

    context: PrivacyContext
    gateway: PrivacyGateway
    authorization: AuthorizationRecord | None
    artifacts: dict[str, PreparedFrameArtifact]
    validator: PrivacyValidator
    source_classification: SourceClassification
    policy_fingerprint: str
    z1_frame_paths: dict[str, Path]


def _raise_privacy_block(
    store: JobStore,
    job_id: str,
    fingerprint: str,
    decision: PrivacyDecision,
    reason_codes: tuple[Any, ...],
) -> NoReturn:
    store.append_privacy_audit_event(
        job_id=job_id,
        event_type="DENY",
        policy_fingerprint=fingerprint,
        decision=decision,
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        reason_codes=tuple(str(code) for code in reason_codes),
    )
    raise PrivacyPolicyError(
        "Privacy policy blocked external recognition (no request was sent)",
        reason_codes=tuple(reason_codes),
        decision=decision,
    )


def _privacy_frame_inputs(
    manifest: JobManifest,
    keyframes: Sequence[KeyframeRecord],
    manual_boxes_by_frame: Mapping[str, Sequence[ManualRedactionBox]] | None = None,
) -> list[FramePrepareInput]:
    boxes_by_frame = manual_boxes_by_frame or {}
    return [
        FramePrepareInput(
            image_path=Path(record.image_path),
            source=SourceRef(
                job_id=manifest.job_id,
                source_id=manifest.video_meta.sha256_head or manifest.job_id,
                frame_id=record.frame_id,
                page_index=record.seq_index,
                timestamp_ms=int(round(record.timestamp_sec * 1000.0)),
            ),
            manual_boxes=tuple(boxes_by_frame.get(record.frame_id, ())),
        )
        for record in keyframes
    ]


def _record_scan_privacy_if_enabled(
    host: PipelineHost,
    store: JobStore,
    manifest: JobManifest,
) -> None:
    """Persist privacy_jobs marker during scan so resume/confirm-extract cannot downgrade."""
    from video_scribe.privacy.policy import (
        PrivacyPolicyEngine,
        resolve_effective_job_privacy_config,
    )
    from video_scribe.schemas.privacy import SourceClassification

    privacy_config = resolve_effective_job_privacy_config(
        store, manifest.job_id, host.config.privacy
    )
    if not privacy_config.enabled:
        return
    policy = PrivacyPolicyEngine(privacy_config)
    existing = store.load_privacy_job(manifest.job_id)
    state = str(existing["state"]) if existing and existing.get("state") else "NEW"
    classification = (
        str(existing["source_classification"])
        if existing and existing.get("source_classification")
        else SourceClassification.UNKNOWN.value
    )
    store.upsert_privacy_job(
        job_id=manifest.job_id,
        privacy_mode=privacy_config.mode,
        state=state,
        source_classification=classification,
        policy_fingerprint=policy.policy_fingerprint,
        policy_snapshot=privacy_config.model_dump(mode="json"),
    )


def _prepare_missing_z1_artifacts(
    *,
    store: JobStore,
    manifest: JobManifest,
    missing_keyframes: Sequence[KeyframeRecord],
    policy: Any,
    privacy_config: Any,
    source_classification: Any,
    authorization: Any,
    destination_id: str,
    model_id: str,
    base_url: str,
    fingerprint: str,
    cancel_token: CancelToken | None,
    manual_boxes_by_frame: Mapping[str, Sequence[ManualRedactionBox]] | None = None,
    manual_boxes_sha256: str = "",
    ocr_provider: Any | None = None,
) -> dict[str, PreparedFrameArtifact]:
    from video_scribe.privacy.engine import PrivacyEngine
    from video_scribe.privacy.models import PrivacyError
    from video_scribe.privacy.validator import PrivacyValidator
    from video_scribe.schemas.privacy import RequestPurpose

    engine = PrivacyEngine(
        policy_engine=policy,
        validator=PrivacyValidator(policy, config=privacy_config),
        ocr_provider=ocr_provider,
    )
    frames = _privacy_frame_inputs(manifest, missing_keyframes, manual_boxes_by_frame)
    try:
        outcome = engine.prepare_job(
            job_id=manifest.job_id,
            frames=frames,
            z1_dir=store.work_dir / "privacy" / "candidates",
            source_classification=source_classification,
            authorization=authorization,
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            destination_id=destination_id,
            model_id=model_id,
            normalized_url=base_url or None,
            cancel_token=cancel_token,
        )
    except PrivacyError as exc:
        _raise_privacy_block(
            store, manifest.job_id, fingerprint,
            exc.decision or PrivacyDecision.BLOCK, exc.reason_codes,
        )
    if outcome.decision != PrivacyDecision.ALLOW:
        _raise_privacy_block(
            store, manifest.job_id, fingerprint,
            outcome.decision, outcome.reason_codes,
        )
    built: dict[str, PreparedFrameArtifact] = {}
    store.save_privacy_findings(manifest.job_id, outcome.findings)
    for artifact in outcome.artifacts:
        if not artifact.artifact_ref.frame_id:
            continue
        built[artifact.artifact_ref.frame_id] = artifact
        try:
            rel_path = artifact.output_path.relative_to(store.work_dir).as_posix()
        except ValueError:
            rel_path = artifact.output_path.name
        store.save_privacy_artifact_ref(
            artifact.artifact_ref,
            job_id=manifest.job_id,
            zone="Z1",
            rel_path=rel_path,
            manual_boxes_sha256=manual_boxes_sha256,
        )
    return built


def _prepare_privacy_stage(
    host: PipelineHost,
    store: JobStore,
    manifest: JobManifest,
    keyframes: Sequence[KeyframeRecord],
    *,
    cancel_token: CancelToken | None = None,
) -> _PrivacyRuntime | None:
    from video_scribe.privacy.engine import load_verified_z1_artifacts
    from video_scribe.privacy.gateway import PrivacyGateway
    from video_scribe.privacy.models import PrivacyError
    from video_scribe.privacy.policy import (
        PrivacyPolicyEngine,
        load_active_job_authorization,
        resolve_effective_job_privacy_config,
    )
    from video_scribe.privacy.validator import PrivacyValidator
    from video_scribe.schemas.privacy import RequestPurpose, SourceClassification

    privacy_config = resolve_effective_job_privacy_config(
        store, manifest.job_id, host.config.privacy
    )
    if not privacy_config.enabled:
        return None
    policy = PrivacyPolicyEngine(privacy_config)
    authorization = getattr(host, "privacy_authorization", None) or (
        load_active_job_authorization(store, manifest.job_id)
    )
    source_classification = (
        authorization.source_classification if authorization else SourceClassification.UNKNOWN
    )
    fingerprint = policy.policy_fingerprint

    # P0-1: read persisted findings/manual boxes BEFORE any write that could
    # downgrade the job or erase the evidence that must keep it blocked.
    persisted_findings = store.list_privacy_findings(manifest.job_id)
    persisted_boxes, persisted_boxes_sha = store.load_privacy_manual_boxes(manifest.job_id)

    gateway = PrivacyGateway(
        store=store,
        policy_engine=policy,
        config=privacy_config,
        cancel_token=cancel_token,
        inner_async_transport=getattr(host, "privacy_gateway_transport", None),
        dns_resolver=getattr(host, "privacy_dns_resolver", None),
    )
    store.upsert_privacy_job(
        job_id=manifest.job_id,
        privacy_mode=privacy_config.mode,
        state="CLASSIFIED",
        source_classification=source_classification,
        policy_fingerprint=fingerprint,
        policy_snapshot=privacy_config.model_dump(mode="json"),
    )
    try:
        evaluation = policy.evaluate_findings(
            tuple(persisted_findings),
            source_classification=source_classification, authorization=authorization,
            purpose=RequestPurpose.RECOGNIZE_BATCH,
        )
    except PrivacyError as exc:
        _raise_privacy_block(
            store, manifest.job_id, fingerprint,
            exc.decision or PrivacyDecision.BLOCK, exc.reason_codes,
        )
    if evaluation.decision != PrivacyDecision.ALLOW:
        _raise_privacy_block(
            store, manifest.job_id, fingerprint,
            evaluation.decision, evaluation.reason_codes,
        )

    effective = host._effective_recognition_config()
    destination_id = _resolve_privacy_destination_id(
        policy,
        effective.base_url,
        effective.model,
        RequestPurpose.RECOGNIZE_BATCH,
    )
    reused = load_verified_z1_artifacts(
        store,
        manifest.job_id,
        policy_fingerprint=fingerprint,
        expected_manual_boxes_sha256=persisted_boxes_sha,
    )
    boxes_by_frame: dict[str, list[ManualRedactionBox]] = {}
    for box in persisted_boxes:
        if box.frame_id:
            boxes_by_frame.setdefault(box.frame_id, []).append(box)
    missing_keyframes = [kf for kf in keyframes if kf.frame_id not in reused]
    artifacts: dict[str, PreparedFrameArtifact] = {
        kf.frame_id: reused[kf.frame_id] for kf in keyframes if kf.frame_id in reused
    }
    if missing_keyframes:
        artifacts.update(
            _prepare_missing_z1_artifacts(
                store=store, manifest=manifest,
                missing_keyframes=missing_keyframes,
                policy=policy, privacy_config=privacy_config,
                source_classification=source_classification,
                authorization=authorization,
                destination_id=destination_id, model_id=effective.model,
                base_url=effective.base_url, fingerprint=fingerprint,
                cancel_token=cancel_token,
                manual_boxes_by_frame=boxes_by_frame,
                manual_boxes_sha256=persisted_boxes_sha,
                ocr_provider=getattr(host, "privacy_ocr_provider", None),
            )
        )
    store.upsert_privacy_job(
        job_id=manifest.job_id,
        privacy_mode=privacy_config.mode,
        state="CANDIDATE_READY",
        source_classification=source_classification,
        policy_fingerprint=fingerprint,
        policy_snapshot=privacy_config.model_dump(mode="json"),
    )
    store.append_privacy_audit_event(
        job_id=manifest.job_id,
        event_type="INSPECT",
        policy_fingerprint=fingerprint,
        decision=PrivacyDecision.ALLOW,
        purpose=RequestPurpose.RECOGNIZE_BATCH,
    )
    context = PrivacyContext(
        enabled=True,
        mode=privacy_config.mode,
        policy_fingerprint=fingerprint,
        authorization_id=authorization.authorization_id if authorization else "",
        destination_id=destination_id,
        artifact_hashes=tuple(
            artifact.artifact_ref.sha256 for artifact in artifacts.values()
        ),
    )
    return _PrivacyRuntime(
        context=context,
        gateway=gateway,
        authorization=authorization,
        artifacts=artifacts,
        validator=PrivacyValidator(policy, config=privacy_config),
        source_classification=source_classification,
        policy_fingerprint=fingerprint,
        z1_frame_paths={
            frame_id: artifact.output_path for frame_id, artifact in artifacts.items()
        },
    )


def _opaque_source_id(job_id: str, source_video: str) -> str:
    import hashlib

    digest = hashlib.sha256(f"{job_id}|{source_video}".encode()).hexdigest()
    return f"opaque_{digest[:16]}"


_UNMATCHED_DESTINATION_ID = "unmatched_destination"


def _resolve_privacy_destination_id(
    policy: Any,
    endpoint: str | None,
    model_id: str,
    purpose: Any,
) -> str:
    """Resolve the configured endpoint to an approved destination id, or fail closed."""
    from video_scribe.privacy.models import PrivacyError

    text = (endpoint or "").strip()
    if not text:
        return _UNMATCHED_DESTINATION_ID
    try:
        _url, destination = policy.normalize_and_check_destination(
            text,
            model_id=model_id or "default",
            purpose=purpose,
        )
    except PrivacyError:
        return _UNMATCHED_DESTINATION_ID
    return str(destination.destination_id)


def _z1_frame_paths_from_store(store: JobStore, job_id: str) -> dict[str, Path]:
    """Map frame ids to persisted Z1 sanitized artifacts (never Z0 keyframes)."""
    paths: dict[str, Path] = {}
    for row in store.list_privacy_artifact_refs(job_id):
        if str(row.get("zone") or "").upper() != "Z1":
            continue
        frame_id = str(row.get("frame_id") or "")
        rel_path = str(row.get("rel_path") or "")
        if not frame_id or not rel_path:
            continue
        path = Path(rel_path)
        if not path.is_absolute():
            path = store.work_dir / path
        paths[frame_id] = path
    return paths


def build_stitch_privacy_kwargs(
    store: JobStore,
    job_id: str,
    privacy_runtime: _PrivacyRuntime | None = None,
    privacy_config: Any | None = None,
) -> dict[str, Any]:
    """Collect PR-009 inputs for ``DocumentStitcher.stitch`` from runtime or persisted rows."""
    from video_scribe.privacy.models import VisualDetectionConfig
    from video_scribe.schemas.document_ir import NormBBox

    regions: dict[str, tuple[NormBBox, ...]] = {}
    for frame_id, artifact in (getattr(privacy_runtime, "artifacts", None) or {}).items():
        unreadable = getattr(artifact.artifact_ref, "unreadable_regions", ()) or ()
        if unreadable:
            regions[frame_id] = tuple(unreadable)
    if not regions:
        for row in store.list_privacy_artifact_refs(job_id):
            if str(row.get("zone") or "").upper() != "Z1":
                continue
            frame_id = str(row.get("frame_id") or "")
            raw = row.get("unreadable_regions")
            if raw is None:
                raw = row.get("unreadable_regions_json")
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw) if raw.strip() else ()
                except ValueError:
                    raw = ()
            parsed: list[NormBBox] = []
            for item in raw or ():
                try:
                    payload = item if isinstance(item, dict) else {
                        "x1": item[0], "y1": item[1], "x2": item[2], "y2": item[3]
                    }
                    parsed.append(
                        item if isinstance(item, NormBBox) else NormBBox.model_validate(payload)
                    )
                except Exception:
                    continue
            if frame_id and parsed:
                regions[frame_id] = tuple(parsed)

    loss_frames = {
        finding.source.frame_id
        for finding in store.list_privacy_findings(job_id)
        if str(finding.policy_reason) == str(ReasonCode.CONTENT_LOSS)
        and finding.source.frame_id
    }
    semantic = getattr(privacy_config, "semantic", None)
    checks = getattr(privacy_config, "checks", None)
    raw_overlap = getattr(semantic, "max_body_overlap_ratio", 0.25)
    raw_conf = getattr(semantic, "min_confidence_for_auto_redact", 0.75)
    visual_config = VisualDetectionConfig(
        enable_repeat=bool(getattr(checks, "visual_repeat", True)),
        enable_logo=bool(getattr(checks, "visual_logo", True)),
        enable_dynamic=bool(getattr(checks, "visual_dynamic", True)),
        logo_template_paths=tuple(
            str(path) for path in (getattr(semantic, "logo_template_paths", ()) or ())
        ),
        max_body_overlap_ratio=float(0.25 if raw_overlap is None else raw_overlap),
        low_confidence_threshold=float(0.75 if raw_conf is None else raw_conf),
    )
    return {
        "frame_unreadable_regions": regions,
        "content_loss_frame_ids": tuple(sorted(loss_frames)),
        "semantic_policy": semantic,
        "visual_config": visual_config,
    }


def build_host_stitch_privacy_kwargs(
    host: Any,
    store: JobStore,
    job_id: str,
    privacy_runtime: _PrivacyRuntime | None,
) -> dict[str, Any]:
    """Resolve effective job privacy config, then collect stitcher PR-009 kwargs."""
    from video_scribe.privacy.policy import resolve_effective_job_privacy_config

    privacy_config = resolve_effective_job_privacy_config(store, job_id, host.config.privacy)
    return build_stitch_privacy_kwargs(store, job_id, privacy_runtime, privacy_config)
