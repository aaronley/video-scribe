"""Obsidian vault bundle and Notion Markdown import package exporters."""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from video_scribe import __version__
from video_scribe.export.markdown import (
    _REDACTION_UNCERTAIN_WARNING,
    _build_markdown_toc,
    _privacy_source_id,
    _render_code,
    _render_equation,
    _render_list,
    _render_table,
    _timestamp_note,
    format_heading_text,
    output_stem,
    should_prepend_title,
)
from video_scribe.export.mermaid_render import _is_valid_mermaid
from video_scribe.export.pdf import _atomic_replace_file, resolve_confined_asset
from video_scribe.schemas.document_ir import (
    BlockType,
    DiagramMode,
    DocumentBlock,
    MergedDocument,
)
from video_scribe.schemas.export import ExportArtifact, ExportFormat, ExportOptions

_FIXED_ZIP_TIME = (2020, 1, 1, 0, 0, 0)


def _yaml_scalar(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _copy_referenced_asset(
    resolved_source: Path,
    bundle_assets_dir: Path,
    source_to_rel: dict[Path, str],
    used_names: set[str],
) -> str:
    """Copy a confined asset once into ``bundle_assets_dir`` and return its relative POSIX path."""
    existing = source_to_rel.get(resolved_source)
    if existing is not None:
        return existing

    bundle_assets_dir.mkdir(parents=True, exist_ok=True)
    stem = resolved_source.stem or "asset"
    suffix = resolved_source.suffix
    candidate = f"{stem}{suffix}"
    counter = 2
    while candidate.casefold() in used_names:
        candidate = f"{stem}_{counter}{suffix}"
        counter += 1
    used_names.add(candidate.casefold())

    target = (bundle_assets_dir / candidate).resolve()
    if not target.is_relative_to(bundle_assets_dir.resolve()):  # pragma: no cover - defensive
        raise ValueError(f"Asset target escaped bundle directory: {candidate}")
    shutil.copy2(resolved_source, target)
    rel = f"assets/{candidate}"
    source_to_rel[resolved_source] = rel
    return rel


def _prepare_bundle_dir(bundle_dir: Path) -> None:
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)


def _write_deterministic_zip(source_dir: Path, zip_path: Path) -> None:
    """Package ``source_dir`` deterministically using sorted POSIX paths and fixed timestamps."""
    files = sorted(
        (path for path in source_dir.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(source_dir).as_posix(),
    )
    tmp_zip = zip_path.with_name(f".{zip_path.name}.{os.getpid()}.tmp")
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in files:
                rel = file_path.relative_to(source_dir).as_posix()
                info = zipfile.ZipInfo(filename=rel, date_time=_FIXED_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, file_path.read_bytes())
        _atomic_replace_file(tmp_zip, zip_path)
    finally:
        tmp_zip.unlink(missing_ok=True)


def _render_bundle_figure(
    block: DocumentBlock,
    block_index: int,
    output_root: Path,
    bundle_assets_dir: Path,
    options: ExportOptions,
    mermaid_png_map: Mapping[int, str],
    source_to_rel: dict[Path, str],
    used_names: set[str],
    warnings: list[str],
    *,
    obsidian_wikilink: bool,
) -> str:
    caption = " ".join(block.text.split())
    alt = caption.replace("]", ")").replace("[", "(") or (
        str(block.figure_type) if block.figure_type else "Figure"
    )
    valid_mermaid = _is_valid_mermaid(block.mermaid_code)
    mermaid_part = (
        f"```mermaid\n{(block.mermaid_code or '').strip()}\n```"
        if valid_mermaid
        else ""
    )

    mermaid_src = (
        resolve_confined_asset(mermaid_png_map.get(block_index), output_root)
        if options.diagram_mode != DiagramMode.CROP and block_index in mermaid_png_map
        else None
    )
    crop_src = resolve_confined_asset(block.figure_asset_path, output_root)

    if block.figure_asset_path and crop_src is None:
        warnings.append(
            f"Figure {block.block_id or block_index}: asset path rejected or missing"
        )

    def _embed(rel_path: str) -> str:
        if obsidian_wikilink:
            return f"![[{rel_path}]]"
        filename = rel_path.split("/", 1)[-1]
        encoded = f"assets/{quote(filename, safe='')}"
        return f"![{alt}]({encoded})"

    parts: list[str] = []
    mode = options.diagram_mode
    if mode == DiagramMode.CROP:
        if crop_src is not None:
            rel = _copy_referenced_asset(
                crop_src, bundle_assets_dir, source_to_rel, used_names
            )
            parts.append(_embed(rel))
        elif mermaid_part:
            parts.append(mermaid_part)
        else:
            parts.append(f"*[Figure unavailable: {alt}]*")
    elif mode == DiagramMode.MERMAID:
        if mermaid_src is not None:
            rel = _copy_referenced_asset(
                mermaid_src, bundle_assets_dir, source_to_rel, used_names
            )
            parts.append(_embed(rel))
        elif mermaid_part:
            parts.append(mermaid_part)
        elif crop_src is not None:
            rel = _copy_referenced_asset(
                crop_src, bundle_assets_dir, source_to_rel, used_names
            )
            parts.append(_embed(rel))
        else:
            parts.append(f"*[Figure unavailable: {alt}]*")
    else:  # HYBRID
        if mermaid_src is not None:
            rel = _copy_referenced_asset(
                mermaid_src, bundle_assets_dir, source_to_rel, used_names
            )
            parts.append(_embed(rel))
        elif mermaid_part:
            parts.append(mermaid_part)
        if crop_src is not None:
            rel = _copy_referenced_asset(
                crop_src, bundle_assets_dir, source_to_rel, used_names
            )
            parts.append(_embed(rel))
        if not parts:
            parts.append(f"*[Figure unavailable: {alt}]*")

    if caption and not caption.startswith("*["):
        parts.append(f"*{caption}*")
    return "\n\n".join(parts)


def _render_bundle_markdown(
    doc: MergedDocument,
    output_dir: Path,
    bundle_dir: Path,
    options: ExportOptions,
    *,
    mermaid_png_map: Mapping[int, str] | None,
    include_toc: bool,
    obsidian_style: bool,
) -> tuple[str, int, list[str]]:
    output_root = Path(output_dir).resolve()
    bundle_assets_dir = bundle_dir / "assets"
    png_map = mermaid_png_map or {}
    source_to_rel: dict[Path, str] = {}
    used_names: set[str] = set()
    warnings: list[str] = []

    sections: list[str] = []
    view = doc.privacy_view
    sanitized = view is not None and view.view_kind == "sanitized"
    if obsidian_style:
        title_fallback = "" if sanitized else Path(doc.source_video).stem
        note_title = " ".join(doc.title.split()) or title_fallback or "Untitled"
        if sanitized and not note_title.strip():
            note_title = _privacy_source_id(doc)
        if sanitized:
            source_label = _privacy_source_id(doc)
        else:
            source_label = doc.source_video.strip() or Path(doc.source_video).name or "unknown"
        created_date = datetime.now(UTC).date().isoformat()
        frontmatter_lines = [
            "---",
            f"title: {_yaml_scalar(note_title)}",
            f"created: {_yaml_scalar(created_date)}",
            f"source: {_yaml_scalar(source_label)}",
            "tags: [video-scribe]",
            f"video_scribe_version: {_yaml_scalar(__version__)}",
        ]
        if view is not None:
            frontmatter_lines.extend(
                [
                    f"privacy_view: {_yaml_scalar(view.view_kind)}",
                    f"policy_fingerprint: {_yaml_scalar(view.policy_fingerprint)}",
                    f"shareable_external: {'true' if view.shareable_external else 'false'}",
                    f"restored: {'true' if view.restored else 'false'}",
                ]
            )
        frontmatter_lines.append("---")
        sections.append("\n".join(frontmatter_lines))

    if not obsidian_style and view is not None:
        sections.append(
            "\n".join(
                [
                    "> [!note] Privacy Shield metadata",
                    f"> privacy_view: {view.view_kind}",
                    f"> shareable_external: {'true' if view.shareable_external else 'false'}",
                    f"> restored: {'true' if view.restored else 'false'}",
                    f"> policy_fingerprint: {view.policy_fingerprint}",
                ]
            )
        )

    title = " ".join(doc.title.split())
    prepended_title = should_prepend_title(doc)
    if prepended_title:
        sections.append(f"# {title}")

    opening_h1_index: int | None = None
    if (
        not prepended_title
        and doc.blocks
        and doc.blocks[0].block_type == BlockType.HEADING
        and (doc.blocks[0].heading_level or 2) == 1
    ):
        opening_h1_index = 0

    toc_section = (
        _build_markdown_toc(doc, skip_opening_h1_index=opening_h1_index)
        if include_toc
        else ""
    )
    toc_inserted = False
    if toc_section and (prepended_title or opening_h1_index is None):
        sections.append(toc_section)
        toc_inserted = True

    footnote_index = 0
    for block_index, block in enumerate(doc.blocks):
        rendered = ""
        if block.block_type == BlockType.HEADING:
            level = max(1, min(6, block.heading_level or 2))
            heading_line = format_heading_text(block)
            rendered = f"{'#' * level} {heading_line}" if heading_line else ""
        elif block.block_type == BlockType.PARAGRAPH:
            rendered = block.text.strip()
        elif block.block_type == BlockType.LIST:
            rendered = _render_list(block.text)
        elif block.block_type == BlockType.TABLE:
            rendered = _render_table(block)
        elif block.block_type == BlockType.CODE:
            rendered = _render_code(block)
        elif block.block_type == BlockType.EQUATION:
            rendered = _render_equation(block)
        elif block.block_type == BlockType.FIGURE:
            rendered = _render_bundle_figure(
                block,
                block_index,
                output_root,
                bundle_assets_dir,
                options,
                png_map,
                source_to_rel,
                used_names,
                warnings,
                obsidian_wikilink=obsidian_style,
            )
        elif block.block_type == BlockType.CALLOUT:
            lines = block.text.strip().splitlines()
            if obsidian_style:
                callout_lines = ["> [!note]"]
                callout_lines.extend(
                    f"> {line}" if line.strip() else ">" for line in lines
                )
                rendered = "\n".join(callout_lines)
            else:
                if not lines:
                    rendered = "> **Note:**"
                else:
                    first = lines[0].strip()
                    notion_lines = [f"> **Note:** {first}" if first else "> **Note:**"]
                    notion_lines.extend(
                        f"> {line}" if line.strip() else ">" for line in lines[1:]
                    )
                    rendered = "\n".join(notion_lines)
        elif block.block_type == BlockType.FOOTNOTE:
            footnote_index += 1
            body_lines = block.text.strip().splitlines()
            if not body_lines:
                rendered = f"[^{footnote_index}]:"
            else:
                parts = [body_lines[0].strip()]
                for line in body_lines[1:]:
                    parts.append(f"    {line.strip()}" if line.strip() else "")
                rendered = f"[^{footnote_index}]: " + "\n".join(parts)
        else:  # pragma: no cover - enum is exhaustive
            rendered = block.text.strip()

        if not rendered:
            continue
        if block.redaction_uncertain:
            rendered = f"{rendered}\n\n{_REDACTION_UNCERTAIN_WARNING}"
        if options.include_timestamps:
            note = _timestamp_note(block)
            if note:
                rendered = f"{rendered}\n\n{note}"
        sections.append(rendered)
        if toc_section and not toc_inserted and block_index == opening_h1_index:
            sections.append(toc_section)
            toc_inserted = True

    text = "\n\n".join(section for section in sections if section.strip()).strip()
    return (text + "\n" if text else ""), len(source_to_rel), warnings


def export_obsidian(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    mermaid_png_map: Mapping[int, str] | None = None,
    include_toc: bool = False,
) -> ExportArtifact:
    """Export an Obsidian-ready folder and deterministic ZIP bundle."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    stem = output_stem(doc)
    bundle_dir = output / f"{stem}_obsidian"
    _prepare_bundle_dir(bundle_dir)

    md_text, assets_count, warnings = _render_bundle_markdown(
        doc,
        output,
        bundle_dir,
        options,
        mermaid_png_map=mermaid_png_map,
        include_toc=include_toc,
        obsidian_style=True,
    )
    md_path = bundle_dir / f"{stem}.md"
    md_path.write_text(md_text, encoding="utf-8")

    zip_path = output / f"{stem}_obsidian.zip"
    _write_deterministic_zip(bundle_dir, zip_path)

    return ExportArtifact(
        format=ExportFormat.OBSIDIAN,
        path=str(zip_path),
        size_bytes=zip_path.stat().st_size,
        engine="obsidian-bundle",
        assets_count=assets_count,
        warnings=warnings,
    )


def export_notion(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    mermaid_png_map: Mapping[int, str] | None = None,
    include_toc: bool = False,
) -> ExportArtifact:
    """Export a Notion Markdown-import folder and deterministic ZIP bundle."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    stem = output_stem(doc)
    bundle_dir = output / f"{stem}_notion"
    _prepare_bundle_dir(bundle_dir)

    md_text, assets_count, warnings = _render_bundle_markdown(
        doc,
        output,
        bundle_dir,
        options,
        mermaid_png_map=mermaid_png_map,
        include_toc=include_toc,
        obsidian_style=False,
    )
    md_path = bundle_dir / f"{stem}.md"
    md_path.write_text(md_text, encoding="utf-8")

    zip_path = output / f"{stem}_notion.zip"
    _write_deterministic_zip(bundle_dir, zip_path)

    return ExportArtifact(
        format=ExportFormat.NOTION,
        path=str(zip_path),
        size_bytes=zip_path.stat().st_size,
        engine="notion-bundle",
        assets_count=assets_count,
        warnings=warnings,
    )
