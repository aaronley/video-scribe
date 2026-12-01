"""Declarative exporter registry for all supported output formats."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from video_scribe.schemas.document_ir import MergedDocument
from video_scribe.schemas.export import (
    ExportArtifact,
    ExportFormat,
    ExportOptions,
)

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@dataclass(slots=True)
class ExporterContext:
    """Everything a single exporter needs, plus reusable shared artifacts."""

    doc: MergedDocument
    output_dir: Path
    options: ExportOptions
    markdown_artifact: ExportArtifact | None = None
    mermaid_png_map: dict[int, str] = field(default_factory=dict)
    mermaid_svg_map: dict[int, str] = field(default_factory=dict)
    render_mermaid: bool | None = None
    render_mermaid_svg: bool | None = None
    mermaid_renderer: Callable[..., Any] | None = None
    include_toc: bool = False
    cancel_token: Any = None


@dataclass(frozen=True, slots=True)
class ExporterSpec:
    """Static description of one exporter and the artifact it produces."""

    format: ExportFormat
    order: int
    requires_mermaid_png: bool
    requires_mermaid_svg: bool
    include_shared_warnings: bool
    artifact_kind: str
    file_extensions: tuple[str, ...]
    mime_types: Mapping[str, str]
    exporter: Callable[[ExporterContext], ExportArtifact]


def _accepts_keyword(func: Callable[..., Any], name: str) -> bool:
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    if name in signature.parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )


def _call_exporter(func: Callable[..., Any], context: ExporterContext, **kwargs: Any) -> Any:
    if context.cancel_token is not None and _accepts_keyword(func, "cancel_token"):
        kwargs["cancel_token"] = context.cancel_token
    return func(**kwargs)


def _export_markdown(context: ExporterContext) -> ExportArtifact:
    import video_scribe.export as export_pkg

    func = export_pkg.export_markdown
    return _call_exporter(
        func,
        context,
        doc=context.doc,
        output_dir=context.output_dir,
        options=context.options,
        source_assets_dir=None,
        sync_source_assets=False,
        render_mermaid_svg=context.render_mermaid_svg,
        mermaid_svg_map=context.mermaid_svg_map,
        mermaid_renderer=context.mermaid_renderer,
        include_toc=context.include_toc,
    )


def _markdown_path(context: ExporterContext) -> Path | None:
    if context.markdown_artifact is None or not context.markdown_artifact.path:
        return None
    return Path(context.markdown_artifact.path)


def _export_docx(context: ExporterContext) -> ExportArtifact:
    import video_scribe.export as export_pkg

    func = export_pkg.export_docx
    return _call_exporter(
        func,
        context,
        doc=context.doc,
        output_dir=context.output_dir,
        options=context.options,
        markdown_path=_markdown_path(context),
        source_assets_dir=None,
        sync_source_assets=False,
        render_mermaid=context.render_mermaid,
        mermaid_png_map=context.mermaid_png_map,
        mermaid_renderer=context.mermaid_renderer,
        include_toc=context.include_toc,
    )


def _export_pdf(context: ExporterContext) -> ExportArtifact:
    import video_scribe.export as export_pkg

    func = export_pkg.export_pdf
    return _call_exporter(
        func,
        context,
        doc=context.doc,
        output_dir=context.output_dir,
        options=context.options,
        mermaid_png_map=context.mermaid_png_map,
        include_toc=context.include_toc,
    )


def _export_obsidian(context: ExporterContext) -> ExportArtifact:
    import video_scribe.export as export_pkg

    func = export_pkg.export_obsidian
    return _call_exporter(
        func,
        context,
        doc=context.doc,
        output_dir=context.output_dir,
        options=context.options,
        mermaid_png_map=context.mermaid_png_map,
        include_toc=context.include_toc,
    )


def _export_notion(context: ExporterContext) -> ExportArtifact:
    import video_scribe.export as export_pkg

    func = export_pkg.export_notion
    return _call_exporter(
        func,
        context,
        doc=context.doc,
        output_dir=context.output_dir,
        options=context.options,
        mermaid_png_map=context.mermaid_png_map,
        include_toc=context.include_toc,
    )


def _export_json_ir(context: ExporterContext) -> ExportArtifact:
    import video_scribe.export as export_pkg

    func = export_pkg.export_json_ir
    return _call_exporter(func, context, doc=context.doc, output_dir=context.output_dir)


_BUILTIN_SPECS: tuple[ExporterSpec, ...] = (
    ExporterSpec(
        format=ExportFormat.MARKDOWN,
        order=0,
        requires_mermaid_png=False,
        requires_mermaid_svg=True,
        include_shared_warnings=True,
        artifact_kind=ExportFormat.MARKDOWN.value,
        file_extensions=(".md",),
        mime_types={".md": "text/markdown; charset=utf-8"},
        exporter=_export_markdown,
    ),
    ExporterSpec(
        format=ExportFormat.DOCX,
        order=1,
        requires_mermaid_png=True,
        requires_mermaid_svg=False,
        include_shared_warnings=True,
        artifact_kind=ExportFormat.DOCX.value,
        file_extensions=(".docx",),
        mime_types={".docx": _DOCX_MIME},
        exporter=_export_docx,
    ),
    ExporterSpec(
        format=ExportFormat.PDF,
        order=2,
        requires_mermaid_png=True,
        requires_mermaid_svg=False,
        include_shared_warnings=True,
        artifact_kind=ExportFormat.PDF.value,
        file_extensions=(".pdf",),
        mime_types={".pdf": "application/pdf"},
        exporter=_export_pdf,
    ),
    ExporterSpec(
        format=ExportFormat.OBSIDIAN,
        order=3,
        requires_mermaid_png=True,
        requires_mermaid_svg=False,
        include_shared_warnings=True,
        artifact_kind=ExportFormat.OBSIDIAN.value,
        file_extensions=(".zip",),
        mime_types={".zip": "application/zip"},
        exporter=_export_obsidian,
    ),
    ExporterSpec(
        format=ExportFormat.NOTION,
        order=4,
        requires_mermaid_png=True,
        requires_mermaid_svg=False,
        include_shared_warnings=True,
        artifact_kind=ExportFormat.NOTION.value,
        file_extensions=(".zip",),
        mime_types={".zip": "application/zip"},
        exporter=_export_notion,
    ),
    ExporterSpec(
        format=ExportFormat.JSON_IR,
        order=5,
        requires_mermaid_png=False,
        requires_mermaid_svg=False,
        include_shared_warnings=False,
        artifact_kind=ExportFormat.JSON_IR.value,
        file_extensions=(".json",),
        mime_types={".json": "application/json; charset=utf-8"},
        exporter=_export_json_ir,
    ),
)

_REGISTRY: dict[ExportFormat, ExporterSpec] = {}


def register_exporter(spec: ExporterSpec, *, replace: bool = False) -> None:
    """Register an exporter, optionally replacing an existing one."""
    if spec.format in _REGISTRY and not replace:
        raise ValueError(f"Exporter for {spec.format.value!r} is already registered")
    if spec.artifact_kind != spec.format.value:
        raise ValueError(
            f"artifact_kind {spec.artifact_kind!r} must equal format value {spec.format.value!r}"
        )
    _REGISTRY[spec.format] = spec


def get_exporter_spec(fmt: ExportFormat) -> ExporterSpec:
    try:
        return _REGISTRY[fmt]
    except KeyError as exc:
        raise KeyError(f"No exporter registered for format {fmt!r}") from exc


def ordered_exporter_specs(formats: Sequence[ExportFormat]) -> list[ExporterSpec]:
    ordered = [get_exporter_spec(fmt) for fmt in dict.fromkeys(formats)]
    return sorted(ordered, key=lambda spec: spec.order)


def registered_exporters() -> dict[ExportFormat, ExporterSpec]:
    return dict(_REGISTRY)


def artifact_mime_map() -> dict[str, str]:
    """Flat extension -> MIME map for Web Studio artifact downloads."""
    mapping: dict[str, str] = {}
    for spec in _REGISTRY.values():
        for extension, mime in spec.mime_types.items():
            mapping.setdefault(extension.lower(), mime)
    return mapping


for _spec in _BUILTIN_SPECS:
    register_exporter(_spec, replace=True)

__all__ = [
    "ExporterContext",
    "ExporterSpec",
    "artifact_mime_map",
    "get_exporter_spec",
    "ordered_exporter_specs",
    "register_exporter",
    "registered_exporters",
]
