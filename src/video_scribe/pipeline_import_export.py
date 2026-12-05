"""Batch import, figure re-crop staging, re-export, and report generation."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from video_scribe.cancellation import CancelToken, JobCancelledError, raise_if_cancelled
from video_scribe.export import (
    ReportArtifact,
    export_document,
    export_inspection_report,
    export_local_restored_document,
)
from video_scribe.ingest.enhance import EnhanceMode
from video_scribe.pipeline_common import (
    PipelineError,
    PipelineHost,
    PipelineResult,
    _accepts_keyword,
    _coerce_batch_entries,
    _is_full_roi,
)
from video_scribe.privacy.figure_reuse import (
    _opaque_source_id,
    build_local_clean_stitch_kwargs,
    compute_export_figure_staging_plan,
)
from video_scribe.privacy.figure_reuse import (
    has_croppable_figures as has_croppable_figures,
)
from video_scribe.privacy.figure_reuse import (
    is_contained_z1_file as is_contained_z1_file,
)
from video_scribe.privacy.figure_reuse import (
    recrop_figures_for_export as recrop_figures_for_export,
)
from video_scribe.privacy.figure_reuse import (
    resolve_verified_z1_frame_paths as _resolve_verified_z1_frame_paths,
)
from video_scribe.privacy.models import PlaceholderValidationReport, PrivacyDecision
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.revision import RevisionError, load_revision_history
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    MergedDocument,
    PrivacyViewMetadata,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions, ExportResult
from video_scribe.schemas.pipeline import JobStatus, StageName, StitchDecision
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    ReasonCode,
    SourceClassification,
)
from video_scribe.schemas.video import KeyframeRecord
from video_scribe.state.store import JobStore

_has_croppable_figures = has_croppable_figures
_is_contained_z1_file = is_contained_z1_file


def _effective_export_privacy(
    store: JobStore | None, document: MergedDocument, configured: Any
) -> Any:
    """Resolve persisted job privacy plus org lock so export never downgrades."""
    if store is None:
        return configured
    from video_scribe.privacy.policy import resolve_effective_job_privacy_config

    return resolve_effective_job_privacy_config(store, document.job_id, configured)


def load_batches(source: Path) -> list[BatchRecognitionResult]:
    """Load and validate ``BatchRecognitionResult`` records from a file or dir."""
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


def validate_batches(
    batches: list[BatchRecognitionResult], keyframe_ids: set[str]
) -> list[BatchRecognitionResult]:
    """Validate batch index contiguity, unique IDs, and known frame IDs."""
    if not batches:
        raise PipelineError("No batches to import")
    ordered = sorted(batches, key=lambda batch: batch.batch_index)
    indexes = [batch.batch_index for batch in ordered]
    if indexes != list(range(len(ordered))):
        raise PipelineError(
            f"Batch indexes must be contiguous 0..{len(ordered) - 1}; got {indexes}"
        )
    batch_ids = [batch.batch_id for batch in ordered]
    duplicates = sorted(
        {batch_id for batch_id in batch_ids if batch_ids.count(batch_id) > 1}
    )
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


_IMPORT_CREDENTIAL_RE = re.compile(
    r"(sk-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"(?:password|passwd|secret|api[_-]?key)\s*[:=]\s*\S+)",
    re.IGNORECASE,
)


def _apply_import_privacy(
    host: PipelineHost,
    store: JobStore,
    manifest: Any,
    batches: Sequence[BatchRecognitionResult],
    document: MergedDocument,
) -> MergedDocument:
    """Mark imported documents untrusted and flag credential-looking content."""
    from video_scribe.privacy.policy import resolve_effective_job_privacy_config

    privacy_config = resolve_effective_job_privacy_config(
        store, manifest.job_id, host.config.privacy
    )
    if not privacy_config.enabled:
        return document
    policy = PrivacyPolicyEngine(privacy_config)
    fingerprint = policy.policy_fingerprint
    store.upsert_privacy_job(
        job_id=manifest.job_id,
        privacy_mode=privacy_config.mode,
        state="imported",
        source_classification=SourceClassification.UNKNOWN,
        policy_fingerprint=fingerprint,
        policy_snapshot=privacy_config.model_dump(mode="json"),
    )
    flagged: list[str] = []
    for batch in batches:
        for block in batch.blocks:
            corpus = " ".join(
                part
                for part in (
                    block.text,
                    " ".join(block.table_headers),
                    *((" ".join(row)) for row in block.table_rows),
                    block.mermaid_code or "",
                )
                if part
            )
            if _IMPORT_CREDENTIAL_RE.search(corpus):
                flagged.append(block.block_id)
    warnings = list(document.warnings)
    if flagged:
        warnings.append(
            "Imported batches contain possible credentials in blocks: "
            + ", ".join(flagged[:20])
        )
        store.append_privacy_audit_event(
            job_id=manifest.job_id,
            event_type="INSPECT",
            policy_fingerprint=fingerprint,
            decision=PrivacyDecision.BLOCK,
            reason_codes=(str(ReasonCode.CREDENTIAL_DETECTED),),
        )
    view = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint=fingerprint,
        restored=False,
        shareable_external=False,
        origin_kind="untrusted_external_import",
        unverified_block_ids=tuple(dict.fromkeys(flagged)),
    )
    return document.model_copy(update={"privacy_view": view, "warnings": warnings})


def _stitch_and_export_imported_batches(
    host: PipelineHost,
    store: JobStore,
    manifest: Any,
    keyframes: list[KeyframeRecord],
    batches: list[BatchRecognitionResult],
    *,
    output_dir: Path | None,
    photo_enhance: str | None,
) -> tuple[Any, MergedDocument, ExportResult]:
    host._progress("Stage 4: stitching imported batches")
    try:
        # Imported batches are stitched offline: never construct a network arbiter.
        stitcher = host._build_stitcher(allow_llm_arbiter=False)
        stitch_kwargs: dict[str, Any] = {
            "job_id": manifest.job_id,
            "source_video": manifest.video_meta.path,
            "detected_mode": manifest.detected_mode,
            "keyframes_by_id": {record.frame_id: record for record in keyframes},
            "assets_dir": store.assets_dir,
            "diagram_mode": host.config.export.diagram_mode,
        }
        if _accepts_keyword(stitcher.stitch, "photo_enhance"):
            stitch_kwargs["photo_enhance"] = (
                photo_enhance
                if photo_enhance is not None
                else host.config.ingest.photo_enhance
            )
        from video_scribe.privacy.policy import resolve_effective_job_privacy_config

        effective_privacy = resolve_effective_job_privacy_config(
            store, manifest.job_id, host.config.privacy
        )
        if effective_privacy.enabled:
            privacy_policy = PrivacyPolicyEngine(effective_privacy)
            privacy_fingerprint = privacy_policy.policy_fingerprint
            stitch_kwargs["privacy_view"] = PrivacyViewMetadata(
                view_kind="sanitized",
                policy_fingerprint=privacy_fingerprint,
                restored=False,
                shareable_external=False,
                origin_kind="untrusted_external_import",
            )
            stitch_kwargs["z1_frame_paths"] = _resolve_verified_z1_frame_paths(
                store, manifest.job_id
            )
            stitch_kwargs["opaque_source_id"] = _opaque_source_id(
                manifest.job_id, str(manifest.video_meta.path)
            )
        else:
            prefer_clean_z1 = bool(
                getattr(host.config.export, "prefer_clean_z1_figures", True)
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
    document = _apply_import_privacy(host, store, manifest, batches, document)
    store.save_merged_document(document)
    host._write_stitch_decisions(store, decisions)
    refreshed = store.update_manifest(current_stage=StageName.STITCH)
    if refreshed is not None:
        manifest = refreshed

    host._progress("Stage 5: exporting Markdown/Word/JSON")
    target = Path(output_dir) if output_dir is not None else store.work_dir / "output"
    export_result = export_document(
        document,
        target,
        host.config.export,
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
    host._progress(f"Done: {len(document.blocks)} blocks -> {target}")
    return manifest, document, export_result


def import_batches(
    host: PipelineHost,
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
    store = JobStore(host._resolve_work_dir(job_id, work_dir))
    manifest = store.load_manifest()
    if manifest is None:
        raise PipelineError(f"No job manifest found in {store.work_dir}; run scan first")
    keyframes = store.load_keyframes()
    if not keyframes:
        raise PipelineError(
            f"No keyframes found in {store.work_dir}; run scan/extract first"
        )

    batches = host._validate_batches(
        host._load_batches(source), {record.frame_id for record in keyframes}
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
            host._progress(f"Imported {len(batches)} batches; stitch/export skipped")
            return batches

        manifest, document, export_result = _stitch_and_export_imported_batches(
            host,
            store,
            manifest,
            keyframes,
            batches,
            output_dir=output_dir,
            photo_enhance=photo_enhance,
        )
    except Exception as exc:
        store.update_manifest(
            status=JobStatus.FAILED,
            error_message=f"{exc.__class__.__name__}: {exc}"[:2000],
        )
        raise

    return PipelineResult(
        job_id=manifest.job_id,
        work_dir=store.work_dir,
        manifest=manifest,
        keyframes=keyframes,
        batches=batches,
        document=document,
        export_result=export_result,
    )


def re_export(
    host: PipelineHost,
    job_id: str | None = None,
    *,
    work_dir: Path | None = None,
    output_dir: Path | None = None,
    options: ExportOptions | None = None,
    photo_enhance: str | None = None,
) -> ExportResult:
    """Re-export formats from an already stitched job directory."""
    store = JobStore(host._resolve_work_dir(job_id, work_dir))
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
    export_options = options if options is not None else host.config.export
    effective_enhance = (
        photo_enhance
        if photo_enhance is not None
        else getattr(export_options, "photo_enhance", None)
    )
    explicit_enhance = photo_enhance is not None or (
        options is not None and getattr(options, "photo_enhance", None) is not None
    )
    sanitized = (
        document.privacy_view is not None
        and document.privacy_view.view_kind == "sanitized"
    )
    prefer_clean_z1 = bool(getattr(export_options, "prefer_clean_z1_figures", True))
    plan = compute_export_figure_staging_plan(
        store,
        document,
        _effective_export_privacy(store, document, host.config.privacy),
        prefer_clean_z1=prefer_clean_z1,
    )
    verified_z1 = plan.verified_z1
    wm_mode = plan.wm_mode
    needs_clean_staging = plan.needs_clean_staging
    needs_original_staging = plan.needs_original_staging
    target = Path(output_dir) if output_dir is not None else store.work_dir / "output"
    if explicit_enhance or needs_clean_staging or needs_original_staging:
        keyframes = store.load_keyframes()
        if keyframes or (needs_clean_staging and verified_z1):
            mode = (
                EnhanceMode(
                    str(
                        effective_enhance
                        if effective_enhance is not None
                        else (photo_enhance or "")
                    )
                )
                if explicit_enhance
                else EnhanceMode.OFF
            )
            with tempfile.TemporaryDirectory(
                prefix="vs-enhanced-assets-", ignore_cleanup_errors=True
            ) as staging_tmp:
                staging = Path(staging_tmp)
                if store.assets_dir.is_dir():
                    shutil.copytree(store.assets_dir, staging, dirs_exist_ok=True)
                recrop_kwargs: dict[str, Any] = {}
                if _accepts_keyword(host._recrop_figures_for_export, "z1_frame_paths"):
                    recrop_kwargs["z1_frame_paths"] = (
                        verified_z1 if (not sanitized and prefer_clean_z1) else None
                    )
                if _accepts_keyword(host._recrop_figures_for_export, "prefer_clean_z1"):
                    recrop_kwargs["prefer_clean_z1"] = prefer_clean_z1
                if _accepts_keyword(
                    host._recrop_figures_for_export, "watermark_attenuation"
                ):
                    recrop_kwargs["watermark_attenuation"] = wm_mode
                host._recrop_figures_for_export(
                    document,
                    keyframes,
                    store.work_dir,
                    staging,
                    mode,
                    **recrop_kwargs,
                )
                return export_document(
                    document, target, export_options, source_assets_dir=staging
                )
    return export_document(
        document, target, export_options, source_assets_dir=store.assets_dir
    )


def export_local_restored(
    host: PipelineHost,
    job_id: str | None = None,
    *,
    work_dir: Path | None = None,
    output_dir: Path | None = None,
    options: ExportOptions | None = None,
    pseudonymizer: Any = None,
    mapping_store: Any = None,
    authorization: AuthorizationRecord,
    audit_sink: Any = None,
    recrop_z0_figures: bool = True,
    cancel_token: CancelToken | None = None,
) -> tuple[MergedDocument, ExportResult, PlaceholderValidationReport]:
    """Restore a sanitized job locally and export it outside the pipeline output."""
    store = JobStore(host._resolve_work_dir(job_id, work_dir))
    document = store.load_merged_document()
    if document is None:
        raise PipelineError(
            f"No merged document found in {store.work_dir}; run extract/resume first"
        )
    view = document.privacy_view
    if view is None or view.view_kind != "sanitized":
        raise PipelineError("Local restore requires a sanitized privacy view document")
    target = (
        Path(output_dir)
        if output_dir is not None
        else store.work_dir / "output_local_full"
    )
    export_options = options if options is not None else host.config.export
    return export_local_restored_document(
        document,
        target,
        export_options,
        pseudonymizer=pseudonymizer,
        mapping_store=mapping_store,
        authorization=authorization,
        audit_sink=audit_sink,
        work_dir=store.work_dir,
        keyframes=store.load_keyframes(),
        recrop_z0_figures=recrop_z0_figures,
        cancel_token=cancel_token,
    )


def generate_report(
    host: PipelineHost,
    job_id: str | None = None,
    *,
    work_dir: Path | None = None,
    output_dir: Path | None = None,
    embed_keyframes: bool = False,
    report_filename: str = "inspection_report.html",
    locale: str = "zh",
) -> ReportArtifact:
    """Render the offline interactive inspection report for a stored job."""
    store = JobStore(host._resolve_work_dir(job_id, work_dir))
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
    host: PipelineHost, job_id: str | None = None, *, work_dir: Path | None = None
) -> tuple[Path, str]:
    """Resolve an existing job dir and authoritative ``job_id`` for ``report --serve``."""
    resolved_work_dir = host._resolve_existing_job_dir(job_id, work_dir)
    store = JobStore(resolved_work_dir)
    document = host._require_merged_document(store)
    return resolved_work_dir, document.job_id


def _load_reexport_target(
    host: PipelineHost, job_id: str | None, work_dir: Path | None
) -> tuple[Path, MergedDocument, Path, list[KeyframeRecord]]:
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
        return resolved_dir, document, resolved_dir / "assets", []

    resolved_dir = host._resolve_existing_job_dir(job_id, work_dir)
    store = JobStore(resolved_dir)
    document_opt = store.load_merged_document()
    if document_opt is None:
        doc_path = resolved_dir / "merged_document.json"
        if doc_path.is_file():
            document_opt = MergedDocument.model_validate_json(
                doc_path.read_text(encoding="utf-8-sig")
            )
        else:
            raise PipelineError(
                f"No merged document found in {resolved_dir}; run extract/resume first"
            )
    return resolved_dir, document_opt, store.assets_dir, store.load_keyframes()


def _apply_selected_roi_paths(
    resolved_dir: Path, keyframes: list[KeyframeRecord]
) -> list[KeyframeRecord]:
    sel_path = resolved_dir / "frame_selection.json"
    if not sel_path.is_file():
        return keyframes
    try:
        sel = json.loads(sel_path.read_text(encoding="utf-8-sig"))
        sel_roi = sel.get("recognized_roi_norm") or sel.get("roi_norm")
        if isinstance(sel_roi, list) and not _is_full_roi(sel_roi):
            return [
                kf.model_copy(
                    update={
                        "image_path": str(
                            resolved_dir / "selected_frames" / f"{kf.frame_id}.png"
                        )
                    }
                )
                if (resolved_dir / "selected_frames" / f"{kf.frame_id}.png").is_file()
                else kf
                for kf in keyframes
            ]
    except (OSError, ValueError):
        pass
    return keyframes


def reexport_job(
    host: PipelineHost,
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
    resolved_dir, document, assets_dir, keyframes = _load_reexport_target(
        host, job_id, work_dir
    )
    base_opts = export_options if export_options is not None else host.config.export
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

    sanitized = (
        document.privacy_view is not None
        and document.privacy_view.view_kind == "sanitized"
    )
    prefer_clean_z1 = bool(getattr(effective_opts, "prefer_clean_z1_figures", True))
    has_state_db = (resolved_dir / "state.db").is_file()
    job_store = (
        JobStore(resolved_dir)
        if has_state_db and not sanitized and has_croppable_figures(document)
        else None
    )
    plan = compute_export_figure_staging_plan(
        job_store,
        document,
        _effective_export_privacy(
            job_store or (JobStore(resolved_dir) if has_state_db else None),
            document,
            host.config.privacy,
        ),
        prefer_clean_z1=prefer_clean_z1,
    )
    verified_z1 = plan.verified_z1
    wm_mode = plan.wm_mode
    needs_clean_staging = plan.needs_clean_staging
    needs_original_staging = plan.needs_original_staging

    if (explicit_enhance or needs_clean_staging or needs_original_staging) and (
        keyframes or (needs_clean_staging and verified_z1)
    ):
        if not sanitized:
            keyframes = _apply_selected_roi_paths(resolved_dir, keyframes)
        mode = (
            EnhanceMode(
                str(
                    effective_enhance
                    if effective_enhance is not None
                    else (photo_enhance or "")
                )
            )
            if explicit_enhance
            else EnhanceMode.OFF
        )
        with tempfile.TemporaryDirectory(
            prefix="vs-enhanced-assets-", ignore_cleanup_errors=True
        ) as staging_tmp:
            staging = Path(staging_tmp)
            if assets_dir.is_dir():
                shutil.copytree(assets_dir, staging, dirs_exist_ok=True)
            recrop_kwargs: dict[str, Any] = {}
            if _accepts_keyword(host._recrop_figures_for_export, "z1_frame_paths"):
                recrop_kwargs["z1_frame_paths"] = (
                    verified_z1 if (not sanitized and prefer_clean_z1) else None
                )
            if _accepts_keyword(host._recrop_figures_for_export, "prefer_clean_z1"):
                recrop_kwargs["prefer_clean_z1"] = prefer_clean_z1
            if _accepts_keyword(
                host._recrop_figures_for_export, "watermark_attenuation"
            ):
                recrop_kwargs["watermark_attenuation"] = wm_mode
            host._recrop_figures_for_export(
                document,
                keyframes,
                resolved_dir,
                staging,
                mode,
                **recrop_kwargs,
            )
            result = export_document(
                document,
                target,
                effective_opts,
                source_assets_dir=staging,
                isolate_format_errors=isolate_format_errors,
                cancel_token=cancel_token,
            )
            host._record_export_artifacts(resolved_dir, result, merge_existing=True)
            return result

    result = export_document(
        document,
        target,
        effective_opts,
        source_assets_dir=assets_dir,
        isolate_format_errors=isolate_format_errors,
        cancel_token=cancel_token,
    )
    host._record_export_artifacts(resolved_dir, result, merge_existing=True)
    return result


def handle_job_error(

    store: JobStore,

    exc: Exception,

    *,

    include_type_on_cancel: bool = True,

) -> None:

    """Persist PAUSED/CANCELLED/FAILED manifest status before re-raising."""

    if isinstance(exc, JobCancelledError):

        msg = (

            f"{exc.__class__.__name__}: {exc}"[:2000]

            if include_type_on_cancel

            else str(exc)[:2000]

        )

        store.update_manifest(

            status=JobStatus.PAUSED if exc.reason == "paused" else JobStatus.CANCELLED,

            error_message=msg,

        )

        return

    store.update_manifest(

        status=JobStatus.FAILED,

        error_message=f"{exc.__class__.__name__}: {exc}"[:2000],

    )



def image_keyframes_intact(keyframes: Sequence[KeyframeRecord], work_dir: Path) -> bool:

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
