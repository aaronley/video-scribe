"""Dual-view export helpers: audience gate, banner text, local restoration (3C)."""

from __future__ import annotations

import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from video_scribe.ingest.enhance import EnhanceMode
from video_scribe.privacy.models import (
    AuditSinkProtocol,
    PlaceholderValidationReport,
    PrivacyPolicyError,
)
from video_scribe.schemas.privacy import AuthorizationRecord, ReasonCode

if TYPE_CHECKING:
    from video_scribe.cancellation import CancelToken
    from video_scribe.privacy.pseudonymizer import (
        EncryptedMappingStore,
        Pseudonymizer,
    )
    from video_scribe.schemas.document_ir import MergedDocument
    from video_scribe.schemas.export import ExportOptions, ExportResult
    from video_scribe.schemas.video import KeyframeRecord

LOCAL_FULL_BANNER = "LOCAL FULL VIEW — DO NOT SHARE EXTERNALLY"
SANITIZED_BANNER = "SANITIZED VIEW (PRIVACY SHIELD)"


def validate_export_audience(
    doc: MergedDocument,
    *,
    audience: Literal["local", "external_sanitized"] = "local",
) -> None:
    """Reject an ``external_sanitized`` export for any non-shareable view."""

    if audience == "local":
        return
    if audience != "external_sanitized":
        raise ValueError(f"Unknown export audience {audience!r}")
    view = doc.privacy_view
    if view is None:
        raise PrivacyPolicyError(
            "External sanitized export requires an explicit sanitized privacy view",
            reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
        )
    if view.view_kind != "sanitized":
        raise PrivacyPolicyError(
            "External export of a local_full document is forbidden",
            reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
        )
    if view.restored:
        raise PrivacyPolicyError(
            "Restored documents may never be exported externally",
            reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
        )
    if not view.shareable_external:
        raise PrivacyPolicyError(
            "Document is not approved for external sharing",
            reason_codes=(ReasonCode.NETWORK_POLICY_VIOLATION,),
        )


def privacy_view_banner_text(doc: MergedDocument) -> str | None:
    """Return the visible export banner for the document's privacy view."""

    view = doc.privacy_view
    if view is None:
        return None
    if view.view_kind == "local_full" or view.restored:
        return LOCAL_FULL_BANNER
    return SANITIZED_BANNER


def export_local_restored_document(
    sanitized_doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    pseudonymizer: Pseudonymizer | None = None,
    mapping_store: EncryptedMappingStore | None = None,
    authorization: AuthorizationRecord,
    audit_sink: AuditSinkProtocol | None = None,
    work_dir: Path | None = None,
    keyframes: Sequence[KeyframeRecord] = (),
    recrop_z0_figures: bool = False,
    cancel_token: CancelToken | None = None,
) -> tuple[MergedDocument, ExportResult, PlaceholderValidationReport]:
    """Restore a sanitized document locally and export it to ``output_dir``.

    The restored document is written only to ``output_dir``; ``work_dir`` (and
    its ``state.db`` / ``merged_document.json``) is never modified. Z0 figure
    recrops are staged in a throwaway temp directory.
    """

    from video_scribe.export import export_document
    from video_scribe.privacy.pseudonymizer import restore_locally

    target = Path(output_dir)
    if work_dir is not None:
        pipeline_output = (Path(work_dir) / "output").resolve()
        if target.resolve() == pipeline_output:
            raise PrivacyPolicyError(
                "Restored local export must not overwrite the sanitized pipeline output",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
            )

    restored_doc, validation = restore_locally(
        sanitized_doc,
        pseudonymizer=pseudonymizer,
        mapping_store=mapping_store,
        authorization=authorization,
        audit_sink=audit_sink,
        expected_job_id=sanitized_doc.job_id,
    )

    assets_dir = (
        Path(work_dir) / "assets" if work_dir is not None else None
    )
    if recrop_z0_figures and work_dir is not None:
        from video_scribe.pipeline_import_export import recrop_figures_for_export

        with tempfile.TemporaryDirectory(prefix="vs_restore_") as staging_raw:
            staging = Path(staging_raw)
            recrop_figures_for_export(
                restored_doc,
                list(keyframes),
                Path(work_dir),
                staging,
                EnhanceMode.OFF,
                prefer_clean_z1=False,
            )
            export_result = export_document(
                restored_doc,
                target,
                options,
                source_assets_dir=staging,
                cancel_token=cancel_token,
            )
    else:
        export_result = export_document(
            restored_doc,
            target,
            options,
            source_assets_dir=assets_dir,
            cancel_token=cancel_token,
        )
    return restored_doc, export_result, validation


__all__ = [
    "LOCAL_FULL_BANNER",
    "SANITIZED_BANNER",
    "export_local_restored_document",
    "privacy_view_banner_text",
    "validate_export_audience",
]
