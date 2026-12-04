"""Export orchestration for Markdown, Word, PDF, Obsidian, Notion, JSON IR, and provenance."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from video_scribe.cancellation import CancelToken, JobCancelledError, raise_if_cancelled
from video_scribe.export.docx import export_docx
from video_scribe.export.knowledge_base import export_notion, export_obsidian
from video_scribe.export.markdown import (
    export_json_ir,
    export_markdown,
    output_stem,
    render_markdown,
    sync_assets,
    write_provenance,
)
from video_scribe.export.mermaid_render import (
    MermaidRendererFn,
    materialize_mermaid_assets,
)
from video_scribe.export.pdf import (
    export_pdf,
    pdf_engine_available,
    render_print_html,
)
from video_scribe.export.privacy_export import (
    export_local_restored_document,
    privacy_view_banner_text,
    validate_export_audience,
)
from video_scribe.export.registry import (
    ExporterContext,
    ExporterSpec,
    artifact_mime_map,
    get_exporter_spec,
    ordered_exporter_specs,
    register_exporter,
    registered_exporters,
)
from video_scribe.export.report import (
    ReportArtifact,
    build_report_payload,
    export_inspection_report,
    format_timestamp_label,
)
from video_scribe.export.review_server import ReviewSyncServer
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.schemas.document_ir import DiagramMode, MergedDocument
from video_scribe.schemas.export import (
    ExportArtifact,
    ExportFormat,
    ExportOptions,
    ExportResult,
)

# Kept for callers that imported the private mapping before the registry existed.
_FORMAT_ORDER = {
    ExportFormat.MARKDOWN: 0,
    ExportFormat.DOCX: 1,
    ExportFormat.PDF: 2,
    ExportFormat.OBSIDIAN: 3,
    ExportFormat.NOTION: 4,
    ExportFormat.JSON_IR: 5,
}


def export_document(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    source_assets_dir: Path | None = None,
    render_mermaid: bool | None = None,
    render_mermaid_svg: bool | None = None,
    mermaid_renderer: MermaidRendererFn | None = None,
    include_toc: bool = False,
    isolate_format_errors: bool = False,
    audience: Literal["local", "external_sanitized"] = "local",
    cancel_token: CancelToken | None = None,
) -> ExportResult:
    """Export every requested format into ``output_dir`` and write provenance."""
    raise_if_cancelled(cancel_token)
    validate_export_audience(doc, audience=audience)
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    specs = ordered_exporter_specs(list(options.formats))
    artifacts: list[ExportArtifact] = []
    markdown_artifact: ExportArtifact | None = None

    _synced, shared_warnings = sync_assets(source_assets_dir, output)

    effective_render_mermaid = (
        render_mermaid
        if render_mermaid is not None
        else bool(getattr(options, "render_mermaid_for_docx", True))
    )
    effective_export_svg = (
        render_mermaid_svg
        if render_mermaid_svg is not None
        else bool(getattr(options, "export_mermaid_svg", False))
    )
    need_png = any(spec.requires_mermaid_png for spec in specs) and effective_render_mermaid
    need_svg = any(spec.requires_mermaid_svg for spec in specs) and effective_export_svg
    png_map: dict[int, str] = {}
    svg_map: dict[int, str] = {}
    if (need_png or need_svg) and options.diagram_mode != DiagramMode.CROP:
        raise_if_cancelled(cancel_token)
        png_map, svg_map = materialize_mermaid_assets(
            doc,
            output,
            write_png=need_png,
            write_svg=need_svg,
            renderer=mermaid_renderer,
            warnings=shared_warnings,
            cancel_token=cancel_token,
        )

    for spec in specs:
        raise_if_cancelled(cancel_token)
        context = ExporterContext(
            doc=doc,
            output_dir=output,
            options=options,
            markdown_artifact=markdown_artifact,
            mermaid_png_map=png_map,
            mermaid_svg_map=svg_map,
            render_mermaid=render_mermaid,
            render_mermaid_svg=render_mermaid_svg,
            mermaid_renderer=mermaid_renderer,
            include_toc=include_toc,
            cancel_token=cancel_token,
        )
        try:
            artifact = spec.exporter(context)
            artifact.format = spec.format
            if spec.include_shared_warnings:
                artifact.warnings = list(shared_warnings) + list(artifact.warnings)
            else:
                artifact.warnings = list(artifact.warnings)
            if spec.format == ExportFormat.MARKDOWN:
                markdown_artifact = artifact
            artifacts.append(artifact)
        except JobCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - optional per-format error isolation
            if not isolate_format_errors:
                raise
            safe_reason = redact_secrets(str(exc) or exc.__class__.__name__, ())
            artifacts.append(
                ExportArtifact(
                    format=spec.format,
                    path="",
                    size_bytes=0,
                    engine="failed",
                    assets_count=0,
                    warnings=[safe_reason],
                )
            )

    raise_if_cancelled(cancel_token)
    provenance_path: str | None = None
    if options.include_provenance_json:
        provenance_path = str(write_provenance(doc, output))

    assets_dir = output / "assets"
    return ExportResult(
        output_dir=str(output),
        artifacts=artifacts,
        provenance_path=provenance_path,
        assets_dir=str(assets_dir) if assets_dir.is_dir() else None,
    )


__all__ = [
    "ExporterContext",
    "ExporterSpec",
    "ReportArtifact",
    "ReviewSyncServer",
    "artifact_mime_map",
    "build_report_payload",
    "export_document",
    "export_docx",
    "export_inspection_report",
    "export_json_ir",
    "export_local_restored_document",
    "export_markdown",
    "export_notion",
    "export_obsidian",
    "export_pdf",
    "format_timestamp_label",
    "get_exporter_spec",
    "ordered_exporter_specs",
    "output_stem",
    "pdf_engine_available",
    "privacy_view_banner_text",
    "register_exporter",
    "registered_exporters",
    "render_markdown",
    "render_print_html",
    "validate_export_audience",
    "write_provenance",
]
