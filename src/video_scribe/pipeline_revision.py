"""Review planning, offline patch application, and VLM-assisted block revision."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from video_scribe.export import ReportArtifact, export_document
from video_scribe.pipeline_common import (
    PipelineError,
    PipelineHost,
    RecognitionNotConfiguredError,
    RevisionApplyResult,
    _write_json_atomic,
)
from video_scribe.recognition.openai_vlm import recognition_is_configured
from video_scribe.revision import (
    BlockPatch,
    BlockReviserFn,
    OpenAIBlockReviser,
    ReviewDocument,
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
from video_scribe.schemas.document_ir import DocumentBlock, MergedDocument
from video_scribe.schemas.export import ExportOptions, ExportResult
from video_scribe.schemas.pipeline import JobManifest
from video_scribe.schemas.video import KeyframeRecord
from video_scribe.state.store import JobStore


def resolve_review_input(
    host: PipelineHost,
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
    target = host._resolve_existing_job_dir(job_id, work_dir)
    candidate = default_review_path(target)
    if not candidate.is_file():
        raise PipelineError(
            f"No review file found at {candidate}; pass --review or annotate "
            "via 'video-scribe report --serve'"
        )
    return candidate, target


def _resolve_revision_target(
    host: PipelineHost,
    review_path: str | Path | None,
    job_id: str | None,
    work_dir: Path | None,
) -> tuple[Path, ReviewDocument, Path]:
    resolved_review, pre_resolved_target = host._resolve_review_input(
        review_path, job_id, work_dir
    )
    review = load_review_document(resolved_review)
    target = (
        pre_resolved_target
        if pre_resolved_target is not None
        else host._resolve_existing_job_dir(
            job_id,
            work_dir,
            inferred_job_id=(
                review.job_id if job_id is None and work_dir is None else None
            ),
        )
    )
    return resolved_review, review, target


def plan_revision(
    host: PipelineHost,
    review_path: str | Path | None = None,
    job_id: str | None = None,
    *,
    work_dir: Path | None = None,
    plan_output_path: Path | None = None,
) -> RevisionPlan:
    """Build (and persist) the zero-VLM revision plan for a review file."""
    resolved_review, review, target = _resolve_revision_target(
        host, review_path, job_id, work_dir
    )
    store = JobStore(target)
    manifest = host._require_revisable_stage(store.load_manifest(), target)
    document = host._require_merged_document(store)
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
    host: PipelineHost,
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
    review = load_review_document(review_path) if review_path is not None else None
    inferred = patch.job_id
    if inferred is None and review is not None:
        inferred = review.job_id
    target = host._resolve_existing_job_dir(
        job_id,
        work_dir,
        inferred_job_id=inferred if job_id is None and work_dir is None else None,
    )
    store = JobStore(target)
    manifest = host._require_revisable_stage(store.load_manifest(), target)
    document = host._require_merged_document(store)
    if patch.job_id is not None and patch.job_id != manifest.job_id:
        raise RevisionError(
            f"Patch job_id {patch.job_id!r} does not match job {manifest.job_id!r}"
        )
    audit_path = patch.review_path
    if review_path is not None and review is not None:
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
    return host._apply_patch_and_cascade(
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


def _resolve_vlm_reviser(
    host: PipelineHost, reviser: BlockReviserFn | None
) -> tuple[BlockReviserFn, bool, str]:
    if reviser is not None:
        model_name = str(
            getattr(reviser, "model_name", "") or getattr(reviser, "__name__", "custom")
        )
        return reviser, False, model_name
    effective = host._effective_recognition_config()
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
    return active, True, str(active.model_name or "custom")


def _run_cached_vlm_revisions(
    host: PipelineHost,
    *,
    manifest: JobManifest,
    store: JobStore,
    document: MergedDocument,
    keyframes: list[KeyframeRecord],
    plan: RevisionPlan,
    active: BlockReviserFn,
    owned: bool,
    model_name: str,
    photo_enhance: str | None,
) -> tuple[list[BlockPatch], list[str]]:
    cache = RevisionCache(store.work_dir, job_id=manifest.job_id)
    edits: list[BlockPatch] = []
    cached_ids: list[str] = []
    enhance_mode = (
        photo_enhance if photo_enhance is not None else host.config.ingest.photo_enhance
    )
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
                schema="video-scribe-revision-patch/1.0",
                job_id=manifest.job_id,
                edits=[produced],
            )
            apply_patch_to_document(
                document,
                dry_run_patch,
                work_dir=store.work_dir,
                keyframes=keyframes,
                dry_run=True,
                photo_enhance=enhance_mode,
            )
            cache.put(key, produced)
            edits.append(produced)
    finally:
        if owned:
            close = getattr(active, "close", None)
            if callable(close):
                close()
    return edits, cached_ids


def revise_with_vlm(
    host: PipelineHost,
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
    resolved_review, review, target = _resolve_revision_target(
        host, review_path, job_id, work_dir
    )
    store = JobStore(target)
    manifest = host._require_revisable_stage(store.load_manifest(), target)
    if review.job_id != manifest.job_id:
        raise RevisionError(
            f"Review job_id {review.job_id!r} does not match job {manifest.job_id!r}"
        )
    document = host._require_merged_document(store)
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
    active, owned, model_name = _resolve_vlm_reviser(host, reviser)
    edits, cached_ids = _run_cached_vlm_revisions(
        host,
        manifest=manifest,
        store=store,
        document=document,
        keyframes=keyframes,
        plan=plan,
        active=active,
        owned=owned,
        model_name=model_name,
        photo_enhance=photo_enhance,
    )
    patch = RevisionPatch(
        schema="video-scribe-revision-patch/1.0",
        job_id=manifest.job_id,
        review_path=str(resolved_review),
        edits=edits,
    )
    return host._apply_patch_and_cascade(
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


def apply_patch_and_cascade(
    host: PipelineHost,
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
            else host.config.ingest.photo_enhance
        ),
    )
    store.save_merged_document(outcome.document)
    entries = [
        RevisionHistoryEntry(
            block_id=edit.block_id,
            action=edit.action,
            changed_fields=list(outcome.changed_fields.get(edit.block_id, [])),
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
            Path(output_dir) if output_dir is not None else store.work_dir / "output"
        )
        export_result = export_document(
            outcome.document,
            target,
            export_options if export_options is not None else host.config.export,
            source_assets_dir=store.assets_dir,
        )
    report_artifact: ReportArtifact | None = None
    if generate_report:
        report_artifact = host.generate_report(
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
