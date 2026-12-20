"""Review planning, offline patch application, and VLM-assisted block revision."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Literal

from video_scribe.export import ReportArtifact, export_document
from video_scribe.pipeline_common import (
    PipelineError,
    PipelineHost,
    RecognitionNotConfiguredError,
    RevisionApplyResult,
    _resolve_privacy_destination_id,
    _write_json_atomic,
    resolve_verified_z1_frame_paths,
)
from video_scribe.privacy.engine import PrivacyEngine
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.models import (
    PrivacyDecision,
    PrivacyPolicyError,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.validator import PrivacyValidator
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
    compute_document_sha256,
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
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
)
from video_scribe.schemas.video import KeyframeRecord
from video_scribe.state.job_lock import acquire_job_lock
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
    host: PipelineHost,
    reviser: BlockReviserFn | None,
    *,
    privacy_config: Any | None = None,
    privacy_gateway: PrivacyGateway | None = None,
    privacy_authorization: AuthorizationRecord | None = None,
    privacy_validator: PrivacyValidator | None = None,
    source_classification: SourceClassification = SourceClassification.UNKNOWN,
    cancel_token: Any | None = None,
    z1_frame_bytes_by_id: dict[str, bytes] | None = None,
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
    privacy_enabled = bool(
        privacy_gateway is not None
        or (privacy_config is not None and privacy_config.enabled)
    )
    if not privacy_enabled and not recognition_is_configured(effective):
        raise RecognitionNotConfiguredError(
            "No VLM API key configured for --vlm; set "
            "VIDEO_SCRIBE_VLM_API_KEY or recognition.api_key"
        )
    active = OpenAIBlockReviser(
        effective,
        privacy_gateway=privacy_gateway,
        privacy_authorization=privacy_authorization,
        privacy_config=privacy_config,
        privacy_validator=privacy_validator,
        source_classification=source_classification,
        cancel_token=cancel_token,
        z1_frame_bytes_by_id=z1_frame_bytes_by_id,
    )
    return active, True, str(active.model_name or "custom")


def _prepare_revision_frames(
    *,
    store: JobStore,
    manifest: JobManifest,
    keyframes: list[KeyframeRecord],
    plan: RevisionPlan,
    policy: PrivacyPolicyEngine,
    privacy_config: Any,
    authorization: AuthorizationRecord | None,
    source_classification: SourceClassification,
    cancel_token: Any | None,
    destination_id: str,
    ocr_provider: Any | None = None,
    local_ocr_mode: str = "auto",
) -> dict[str, bytes]:
    """Sanitize only the candidate keyframes needed for block revision."""
    from video_scribe.privacy.engine import load_verified_z1_artifacts
    from video_scribe.privacy.ocr_adapter import resolve_local_ocr_provider

    reused = load_verified_z1_artifacts(
        store, manifest.job_id, policy_fingerprint=policy.policy_fingerprint
    )
    effective_ocr = resolve_local_ocr_provider(
        local_ocr_mode,
        explicit_provider=ocr_provider,
        ocr_deep_scan=bool(
            getattr(getattr(privacy_config, "checks", None), "ocr_deep_scan", True)
        ),
    )
    engine = PrivacyEngine(
        policy_engine=policy,
        validator=PrivacyValidator(policy, config=privacy_config),
        ocr_provider=effective_ocr,
        require_visual_ocr=(str(local_ocr_mode).strip().lower() == "on"),
    )
    by_id = {record.frame_id: record for record in keyframes}
    frozen: dict[str, bytes] = {}
    for target in plan.targets:
        for frame_id in target.frame_ids[:4]:
            if frame_id in frozen or frame_id not in by_id:
                continue
            if frame_id in reused:
                frozen[frame_id] = reused[frame_id].frozen_bytes
                continue
            artifact = engine.prepare_frame(
                Path(by_id[frame_id].image_path),
                z1_dir=store.work_dir / "privacy" / "candidates",
                source=SourceRef(
                    job_id=manifest.job_id,
                    source_id=manifest.video_meta.sha256_head or manifest.job_id,
                    frame_id=frame_id,
                ),
                source_classification=source_classification,
                authorization=authorization,
                purpose=RequestPurpose.BLOCK_REVISION,
                destination_id=destination_id,
                cancel_token=cancel_token,
            )
            frozen[frame_id] = artifact.frozen_bytes
    return frozen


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
    privacy_fingerprint: str = "",
    privacy_mode: bool = False,
    z1_frame_bytes_by_id: dict[str, bytes] | None = None,
) -> tuple[list[BlockPatch], list[str]]:
    cache = RevisionCache(
        store.work_dir,
        job_id=manifest.job_id,
        policy_fingerprint=privacy_fingerprint,
        privacy_mode=privacy_mode,
    )
    edits: list[BlockPatch] = []
    cached_ids: list[str] = []
    enhance_mode = (
        photo_enhance if photo_enhance is not None else host.config.ingest.photo_enhance
    )
    try:
        for item in plan.targets:
            frame_digest = ""
            if privacy_mode:
                digest = hashlib.sha256()
                for frame_id in item.frame_ids:
                    digest.update(frame_id.encode("utf-8"))
                    digest.update((z1_frame_bytes_by_id or {}).get(frame_id, b""))
                frame_digest = digest.hexdigest()
            key = cache_key(
                job_id=manifest.job_id,
                block_id=item.block_id,
                status=item.status,
                review_note=item.note,
                model_name=model_name,
                current_block=item.current_block,
                frame_ids=item.frame_ids,
                policy_fingerprint=privacy_fingerprint,
                privacy_mode=privacy_mode,
                frame_digest=frame_digest,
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
                keyframe_ids=list(item.frame_ids),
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
            sanitized_doc = (
                document.privacy_view is not None
                and document.privacy_view.view_kind == "sanitized"
            )
            prefer_clean_z1 = bool(
                getattr(host.config.export, "prefer_clean_z1_figures", True)
            )
            rev_z1_paths = (
                resolve_verified_z1_frame_paths(store, document.job_id)
                if sanitized_doc or prefer_clean_z1
                else None
            )
            apply_patch_to_document(
                document,
                dry_run_patch,
                work_dir=store.work_dir,
                keyframes=keyframes,
                dry_run=True,
                photo_enhance=enhance_mode,
                z1_frame_paths=rev_z1_paths,
                prefer_clean_z1=prefer_clean_z1,
            )
            cache.put(key, produced)
            edits.append(produced)
    finally:
        if owned:
            close = getattr(active, "close", None)
            if callable(close):
                close()
    return edits, cached_ids


def _prepare_revision_privacy(
    host: PipelineHost,
    *,
    store: JobStore,
    manifest: JobManifest,
    document: MergedDocument,
    keyframes: list[KeyframeRecord],
    plan: RevisionPlan,
    reviser: BlockReviserFn | None,
    privacy_config: Any | None,
    privacy_gateway: PrivacyGateway | None,
    privacy_authorization: AuthorizationRecord | None,
    cancel_token: Any | None,
    allow_untrusted_external_revision: bool,
) -> tuple[
    Any,
    PrivacyGateway | None,
    AuthorizationRecord | None,
    str,
    dict[str, bytes],
    SourceClassification,
]:
    from video_scribe.privacy.models import PrivacyValidationError
    from video_scribe.privacy.ocr_adapter import resolve_local_ocr_provider
    from video_scribe.privacy.policy import (
        load_active_job_authorization,
        resolve_effective_job_privacy_config,
    )

    base_config = privacy_config if privacy_config is not None else host.config.privacy
    config = resolve_effective_job_privacy_config(store, manifest.job_id, base_config)
    from video_scribe.schemas.privacy import ProcessingProfile

    effective_profile = config.effective_processing_profile
    zero_media_profile = effective_profile in {
        ProcessingProfile.STRUCTURED_ONLY,
        ProcessingProfile.TASK_MINIMAL,
    }
    # A plan with no targets is a no-op revision; only fail closed when an external
    # VLM would actually be asked to do work (or the plan is unknown).
    needs_reviser = plan is None or bool(getattr(plan, "targets", ()))
    if effective_profile == ProcessingProfile.LOCAL_ONLY and reviser is None and needs_reviser:
        raise PrivacyPolicyError(
            "Privacy profile local_only (or offline mode) forbids external VLM revision",
            reason_codes=(ReasonCode.OFFLINE_MODE,),
            decision=PrivacyDecision.LOCAL_ONLY,
        )
    if zero_media_profile and reviser is None and needs_reviser:
        raise PrivacyPolicyError(
            "Privacy profile structured_only/task_minimal forbids media VLM revision",
            reason_codes=(
                ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE,
                ReasonCode.PROFILE_DOWNGRADE_FORBIDDEN,
            ),
            decision=PrivacyDecision.LOCAL_ONLY,
        )
    authorization = (
        privacy_authorization
        if privacy_authorization is not None
        else getattr(host, "privacy_authorization", None)
    )
    if config.enabled and authorization is None:
        authorization = load_active_job_authorization(store, manifest.job_id)
    if not (privacy_gateway is not None or (config is not None and config.enabled)):
        return config, privacy_gateway, authorization, "", {}, SourceClassification.UNKNOWN
    assert config is not None
    if reviser is None:
        view = document.privacy_view
        if (
            view is not None
            and view.origin_kind == "untrusted_external_import"
            and not allow_untrusted_external_revision
        ):
            raise PrivacyPolicyError(
                "Refusing to auto-send an untrusted external import to a VLM "
                "without explicit human review approval",
                reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
                decision=PrivacyDecision.BLOCK,
            )
    policy = (
        privacy_gateway.policy_engine
        if privacy_gateway is not None
        else PrivacyPolicyEngine(config)
    )
    if privacy_gateway is None:
        privacy_gateway = PrivacyGateway(
            store=store, policy_engine=policy, config=config, cancel_token=cancel_token
        )
    source_classification = (
        authorization.source_classification
        if authorization is not None
        else SourceClassification.UNKNOWN
    )
    local_ocr_mode = str(getattr(host, "privacy_local_ocr", "auto")).strip().lower()
    try:
        local_ocr_provider = resolve_local_ocr_provider(
            local_ocr_mode,
            explicit_provider=getattr(host, "privacy_ocr_provider", None),
            ocr_deep_scan=bool(
                getattr(getattr(config, "checks", None), "ocr_deep_scan", True)
            ),
        )
    except PrivacyValidationError as exc:
        raise PrivacyPolicyError(
            "Privacy policy blocked VLM revision because required local OCR is unavailable",
            reason_codes=exc.reason_codes,
            decision=PrivacyDecision.BLOCK,
        ) from exc
    frozen = (
        {}
        if zero_media_profile
        else _prepare_revision_frames(
            store=store,
            manifest=manifest,
            keyframes=keyframes,
            plan=plan,
            policy=policy,
            privacy_config=config,
            authorization=authorization,
            source_classification=source_classification,
            cancel_token=cancel_token,
            destination_id=_resolve_privacy_destination_id(
                policy,
                host._effective_recognition_config().base_url,
                host._effective_recognition_config().model,
                RequestPurpose.BLOCK_REVISION,
            ),
            ocr_provider=local_ocr_provider,
            local_ocr_mode=local_ocr_mode,
        )
    )
    return (
        config,
        privacy_gateway,
        authorization,
        policy.policy_fingerprint,
        frozen,
        source_classification,
    )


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
    privacy_config: Any | None = None,
    privacy_gateway: PrivacyGateway | None = None,
    privacy_authorization: AuthorizationRecord | None = None,
    privacy_validator: PrivacyValidator | None = None,
    cancel_token: Any | None = None,
    allow_untrusted_external_revision: bool = False,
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
    (
        privacy_config,
        privacy_gateway,
        privacy_authorization,
        privacy_fingerprint,
        z1_frame_bytes_by_id,
        source_classification,
    ) = _prepare_revision_privacy(
        host,
        store=store,
        manifest=manifest,
        document=document,
        keyframes=keyframes,
        plan=plan,
        reviser=reviser,
        privacy_config=privacy_config,
        privacy_gateway=privacy_gateway,
        privacy_authorization=privacy_authorization,
        cancel_token=cancel_token,
        allow_untrusted_external_revision=allow_untrusted_external_revision,
    )
    privacy_enabled = bool(
        privacy_gateway is not None
        or (privacy_config is not None and privacy_config.enabled)
    )
    active, owned, model_name = _resolve_vlm_reviser(
        host,
        reviser,
        privacy_config=privacy_config,
        privacy_gateway=privacy_gateway,
        privacy_authorization=privacy_authorization,
        privacy_validator=privacy_validator,
        source_classification=source_classification,
        cancel_token=cancel_token,
        z1_frame_bytes_by_id=z1_frame_bytes_by_id,
    )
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
        privacy_fingerprint=privacy_fingerprint,
        privacy_mode=privacy_enabled,
        z1_frame_bytes_by_id=z1_frame_bytes_by_id,
    )
    patch = RevisionPatch(
        schema="video-scribe-revision-patch/1.0",
        job_id=manifest.job_id,
        review_path=str(resolved_review),
        base_document_sha256=plan.base_document_sha256 or compute_document_sha256(document),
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
    with acquire_job_lock(store.work_dir, operation=f"revise:{source}"):
        return _apply_patch_and_cascade_locked(
            host, patch=patch, store=store, manifest=manifest, document=document,
            keyframes=keyframes, source=source, review_path=review_path,
            output_dir=output_dir, export_options=export_options, run_export=run_export,
            generate_report=generate_report, report_locale=report_locale,
            embed_keyframes=embed_keyframes, cached_block_ids=cached_block_ids,
            photo_enhance=photo_enhance,
        )


def _apply_patch_and_cascade_locked(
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
    sanitized_doc = (
        document.privacy_view is not None
        and document.privacy_view.view_kind == "sanitized"
    )
    effective_export = (
        export_options if export_options is not None else host.config.export
    )
    prefer_clean_z1 = bool(
        getattr(effective_export, "prefer_clean_z1_figures", True)
    )
    patch_z1_paths = (
        resolve_verified_z1_frame_paths(store, document.job_id)
        if sanitized_doc or prefer_clean_z1
        else None
    )
    latest_revision_id = (
        history.revisions[-1].revision_id
        if history is not None and history.revisions
        else None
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
        z1_frame_paths=patch_z1_paths,
        prefer_clean_z1=prefer_clean_z1,
        current_revision_id=latest_revision_id,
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
