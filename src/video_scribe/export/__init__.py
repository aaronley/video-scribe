"""Export orchestration for Markdown, Word, JSON IR, and provenance artifacts."""

from __future__ import annotations

from pathlib import Path

from video_scribe.export.docx import export_docx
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
from video_scribe.export.report import (
    ReportArtifact,
    build_report_payload,
    export_inspection_report,
    format_timestamp_label,
)
from video_scribe.export.review_server import ReviewSyncServer
from video_scribe.schemas.document_ir import DiagramMode, MergedDocument
from video_scribe.schemas.export import (
    ExportArtifact,
    ExportFormat,
    ExportOptions,
    ExportResult,
)

_FORMAT_ORDER = {
    ExportFormat.MARKDOWN: 0,
    ExportFormat.DOCX: 1,
    ExportFormat.JSON_IR: 2,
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
) -> ExportResult:
    """Export every requested format into ``output_dir`` and write provenance."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    requested = list(dict.fromkeys(options.formats))
    ordered = sorted(requested, key=lambda fmt: _FORMAT_ORDER.get(fmt, 99))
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
    need_png = ExportFormat.DOCX in ordered and effective_render_mermaid
    need_svg = ExportFormat.MARKDOWN in ordered and effective_export_svg
    png_map: dict[int, str] = {}
    svg_map: dict[int, str] = {}
    if (need_png or need_svg) and options.diagram_mode != DiagramMode.CROP:
        png_map, svg_map = materialize_mermaid_assets(
            doc,
            output,
            write_png=need_png,
            write_svg=need_svg,
            renderer=mermaid_renderer,
            warnings=shared_warnings,
        )

    for fmt in ordered:
        if fmt == ExportFormat.MARKDOWN:
            markdown_artifact = export_markdown(
                doc,
                output,
                options,
                source_assets_dir=None,
                sync_source_assets=False,
                render_mermaid_svg=render_mermaid_svg,
                mermaid_svg_map=svg_map,
                mermaid_renderer=mermaid_renderer,
                include_toc=include_toc,
            )
            markdown_artifact.warnings = shared_warnings + markdown_artifact.warnings
            artifacts.append(markdown_artifact)
        elif fmt == ExportFormat.DOCX:
            docx_artifact = export_docx(
                doc,
                output,
                options,
                markdown_path=(
                    Path(markdown_artifact.path) if markdown_artifact is not None else None
                ),
                source_assets_dir=None,
                sync_source_assets=False,
                render_mermaid=render_mermaid,
                mermaid_png_map=png_map,
                mermaid_renderer=mermaid_renderer,
                include_toc=include_toc,
            )
            docx_artifact.warnings = shared_warnings + docx_artifact.warnings
            artifacts.append(docx_artifact)
        elif fmt == ExportFormat.JSON_IR:
            artifacts.append(export_json_ir(doc, output))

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
    "ReportArtifact",
    "ReviewSyncServer",
    "build_report_payload",
    "export_document",
    "export_docx",
    "export_inspection_report",
    "export_json_ir",
    "export_markdown",
    "format_timestamp_label",
    "output_stem",
    "render_markdown",
    "write_provenance",
]
