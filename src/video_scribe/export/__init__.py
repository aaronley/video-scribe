"""Export orchestration for Markdown, Word, JSON IR, and provenance artifacts."""

from __future__ import annotations

from pathlib import Path

from video_scribe.export.docx import export_docx
from video_scribe.export.markdown import (
    export_json_ir,
    export_markdown,
    output_stem,
    render_markdown,
    write_provenance,
)
from video_scribe.export.report import (
    ReportArtifact,
    build_report_payload,
    export_inspection_report,
    format_timestamp_label,
)
from video_scribe.schemas.document_ir import MergedDocument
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
) -> ExportResult:
    """Export every requested format into ``output_dir`` and write provenance."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    requested = list(dict.fromkeys(options.formats))
    ordered = sorted(requested, key=lambda fmt: _FORMAT_ORDER.get(fmt, 99))
    artifacts: list[ExportArtifact] = []
    markdown_artifact: ExportArtifact | None = None

    for fmt in ordered:
        if fmt == ExportFormat.MARKDOWN:
            markdown_artifact = export_markdown(
                doc,
                output,
                options,
                source_assets_dir=source_assets_dir,
            )
            artifacts.append(markdown_artifact)
        elif fmt == ExportFormat.DOCX:
            artifacts.append(
                export_docx(
                    doc,
                    output,
                    options,
                    markdown_path=(
                        Path(markdown_artifact.path) if markdown_artifact is not None else None
                    ),
                    source_assets_dir=source_assets_dir,
                )
            )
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
