"""Shared pipeline exceptions, result dataclasses, path/ROI helpers, and host protocol."""

from __future__ import annotations

import inspect
import json
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from video_scribe.cancellation import CancelToken
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.export import ReportArtifact
from video_scribe.ingest.extractor import RoiDetectorFn
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.schemas.document_ir import BatchRecognitionResult, MergedDocument
from video_scribe.schemas.export import ExportOptions, ExportResult
from video_scribe.schemas.pipeline import JobManifest, StageName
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
        self, *, photo_enhance: str | None = None
    ) -> RecognizerBackend: ...
    def _build_stitcher(
        self,
        *,
        allow_llm_arbiter: bool = True,
        cancel_token: CancelToken | None = None,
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
