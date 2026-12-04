"""Clean GitHub-Flavored Markdown, JSON IR, and provenance export."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from video_scribe.export.mermaid_render import (
    MermaidRendererFn,
    _is_valid_mermaid,
    materialize_mermaid_assets,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DiagramMode,
    DocumentBlock,
    MergedDocument,
)
from video_scribe.schemas.export import ExportArtifact, ExportFormat, ExportOptions

_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_INVALID_STEM_RE = re.compile(r"[^\w.-]+")
_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def output_stem(document: MergedDocument) -> str:
    """Stable, filesystem-safe output stem derived from the document title."""
    view = document.privacy_view
    sanitized = view is not None and view.view_kind == "sanitized"
    fallback = "" if sanitized else Path(document.source_video).stem
    candidate = document.title.strip() or fallback or "document"
    if sanitized and not document.title.strip():
        candidate = _privacy_source_id(document)
    slug = _INVALID_STEM_RE.sub("-", candidate).strip("-._")
    slug = slug[:60].rstrip("-._").lower() or "document"
    base, separator, suffix = slug.partition(".")
    if base in _WINDOWS_RESERVED_STEMS:
        slug = f"{base}_doc{separator}{suffix}"
        slug = slug[:60].rstrip("-._") or "document"
    return slug


_REDACTION_UNCERTAIN_WARNING = (
    "> [!WARNING] [redaction_uncertain] Portions of this block overlap a masked region; "
    "occluded content was not fabricated. Verify against the local original."
)


def format_heading_text(block: DocumentBlock) -> str:
    """Format heading text with optional ``heading_numbering`` without duplicating prefixes.

    Local 7B-8B VLMs frequently put ``"1.1.2"`` in ``heading_numbering`` while also
    including ``"1.1.2 Title"`` in ``text``. Deduplicate only on clean token
    boundaries so ``"1.1"`` never collides with ``"1.1.2 Title"`` or ``"1"`` with
    ``"100 Tips"``.
    """
    numbering = " ".join((block.heading_numbering or "").split())
    text = " ".join(block.text.split())
    if not numbering:
        return text
    if not text:
        return numbering

    candidates = [numbering]
    if numbering.endswith((".", "、")) and len(numbering) > 1:
        candidates.append(numbering[:-1])

    folded_text = text.casefold()
    for prefix in candidates:
        folded_prefix = prefix.casefold()
        if not folded_text.startswith(folded_prefix):
            continue
        rest = text[len(prefix) :]
        if not rest:
            return text
        first = rest[0]
        if first.isspace() or first in {"、", ":", "：", "-", "—", "–", ")", "）"}:
            return text
        if first == "." and (len(rest) == 1 or not rest[1].isalnum()):
            return text
    return f"{numbering} {text}"


def should_prepend_title(document: MergedDocument) -> bool:
    """Return True if an explicit top-level H1 title should be prepended."""
    title = " ".join(document.title.split())
    if not title:
        return False
    first_heading = next(
        (block for block in document.blocks if block.block_type == BlockType.HEADING),
        None,
    )
    if first_heading is None:
        return True
    heading_text = " ".join(first_heading.text.split())
    numbered_text = format_heading_text(first_heading)
    return title not in {heading_text, numbered_text}


def sync_assets(
    source_assets_dir: Path | None,
    output_dir: Path,
) -> tuple[int, list[str]]:
    """Copy source assets into ``output_dir/assets`` and return ``(count, warnings)``."""
    destination = output_dir / "assets"
    destination.mkdir(parents=True, exist_ok=True)
    if source_assets_dir is None:
        count = sum(1 for path in destination.rglob("*") if path.is_file())
        return count, []
    source = Path(source_assets_dir)
    if not source.is_dir():
        return 0, [f"Source assets directory does not exist: {source}"]
    if source.resolve() == destination.resolve():
        count = sum(1 for path in destination.rglob("*") if path.is_file())
        return count, []

    copied = 0
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        try:
            relative = path.relative_to(source)
        except ValueError:  # pragma: no cover - defensive
            relative = Path(path.name)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copied += 1
    return copied, []


def _assets_exist(output_dir: Path) -> dict[str, str]:
    assets = output_dir / "assets"
    if not assets.is_dir():
        return {}
    return {
        path.name: f"assets/{path.name}"
        for path in sorted(assets.iterdir())
        if path.is_file()
    }


def _asset_link(block: DocumentBlock, asset_names: dict[str, str]) -> str | None:
    raw = (block.figure_asset_path or "").strip()
    if not raw:
        return None
    normalized = raw.replace("\\", "/")
    name = Path(normalized).name
    if name in asset_names:
        return asset_names[name]
    if normalized.startswith("assets/"):
        return normalized
    return f"assets/{name}"


def count_assets(output_dir: Path) -> int:
    """Count real files currently present under ``output_dir/assets``."""
    assets = Path(output_dir) / "assets"
    if not assets.is_dir():
        return 0
    return sum(1 for path in assets.rglob("*") if path.is_file())


def _escape_cell(cell: str) -> str:
    return cell.replace("|", "\\|").replace("\r", " ").replace("\n", "<br>").strip()


def _render_table(block: DocumentBlock) -> str:
    headers = [_escape_cell(cell) for cell in block.table_headers]
    rows = [[_escape_cell(cell) for cell in row] for row in block.table_rows]
    width = max([len(headers), *(len(row) for row in rows)], default=0)
    if width == 0:
        return block.text.strip()
    headers += [""] * (width - len(headers))
    padded = [row + [""] * (width - len(row)) for row in rows]
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * width) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in padded]
    return "\n".join(lines)


def _render_code(block: DocumentBlock) -> str:
    text = block.text.rstrip("\n")
    fence = "````" if "```" in text else "```"
    language = (block.code_language or "").strip()
    return f"{fence}{language}\n{text}\n{fence}"


def _render_equation(block: DocumentBlock) -> str:
    expression = block.text.strip()
    if len(expression) >= 4 and expression.startswith("$$") and expression.endswith("$$"):
        expression = expression[2:-2].strip()
    elif len(expression) >= 2 and expression.startswith("$") and expression.endswith("$"):
        expression = expression[1:-1].strip()
    if block.equation_display:
        return f"$$\n{expression}\n$$"
    return f"${expression}$"


def _render_list(text: str) -> str:
    lines = [line.rstrip() for line in text.strip().splitlines()]
    if not lines:
        return ""
    if _LIST_MARKER_RE.match(lines[0]):
        return "\n".join(lines)
    return "\n".join(f"- {line}" if line.strip() else "" for line in lines)


def _render_figure(
    block: DocumentBlock,
    mode: DiagramMode,
    asset_names: dict[str, str],
    warnings: list[str],
    *,
    mermaid_image: str | None = None,
    replace_crop_with_mermaid_image: bool = False,
    omit_mermaid_source_when_crop_present: bool = False,
    mermaid_crop_fallback: bool = False,
    image_alt: str | None = None,
) -> str:
    link = _asset_link(block, asset_names)
    caption = " ".join(block.text.split())
    valid_mermaid = _is_valid_mermaid(block.mermaid_code)
    alt = caption.replace("]", ")").replace("[", "(") or block.figure_type or "Figure"
    rendered_alt = image_alt or alt
    label = block.block_id or "(unnamed)"

    mermaid_part = f"```mermaid\n{(block.mermaid_code or '').strip()}\n```" if valid_mermaid else ""
    image_part = f"![{alt}]({link})" if link else ""
    mermaid_image_part = f"![{rendered_alt}]({mermaid_image})" if mermaid_image else ""
    parts: list[str] = []

    if mode == DiagramMode.MERMAID:
        if mermaid_image_part:
            parts.append(mermaid_image_part)
        elif valid_mermaid and image_part and (
            omit_mermaid_source_when_crop_present or mermaid_crop_fallback
        ):
            parts.append(image_part)
            warnings.append(
                f"Figure {label}: Mermaid rendering unavailable or disabled, "
                "embedded crop instead"
            )
        elif valid_mermaid:
            parts.append(mermaid_part)
            if mermaid_crop_fallback:
                warnings.append(
                    f"Figure {label}: Mermaid rendering unavailable or disabled, "
                    "kept Mermaid source"
                )
        elif image_part:
            parts.append(image_part)
            warnings.append(f"Figure {label}: invalid Mermaid, used crop")
        else:
            parts.append(f"*[Figure unavailable: {alt}]*")
    elif mode == DiagramMode.CROP:
        if image_part:
            parts.append(image_part)
        elif valid_mermaid:
            parts.append(mermaid_part)
            warnings.append(f"Figure {label}: crop missing, used Mermaid")
        else:
            parts.append(f"*[Figure unavailable: {alt}]*")
    else:  # HYBRID
        if mermaid_image_part:
            parts.append(mermaid_image_part)
            if image_part and not replace_crop_with_mermaid_image:
                parts.append(image_part)
        elif omit_mermaid_source_when_crop_present and valid_mermaid and image_part:
            parts.append(image_part)
            warnings.append(
                f"Figure {label}: Mermaid render unavailable, embedded crop instead"
            )
        else:
            if mermaid_part:
                parts.append(mermaid_part)
            if image_part:
                parts.append(image_part)
            if not parts:
                parts.append(f"*[Figure unavailable: {alt}]*")

    if caption and not caption.startswith("*["):
        parts.append(f"*{caption}*")
    return "\n\n".join(parts)


def _timestamp_note(block: DocumentBlock) -> str:
    provenance = block.provenance
    if provenance is None:
        return ""
    frames = ",".join(provenance.frame_ids[:3])
    return f"<!-- t={provenance.timestamp_start:.2f}s frames={frames} -->"


def _has_cjk_text(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _github_heading_slug(text: str) -> str:
    """Compute a GitHub-Flavored Markdown heading anchor slug preserving Unicode/CJK."""
    folded = unicodedata.normalize("NFKC", text).strip().casefold()
    cleaned = re.sub(r"[^\w\s-]", "", folded, flags=re.UNICODE)
    slug = re.sub(r"\s+", "-", cleaned.strip())
    return slug or "section"


def _build_markdown_toc(
    document: MergedDocument,
    *,
    skip_opening_h1_index: int | None,
) -> str:
    """Build a GFM bullet-list Table of Contents for headings up to level 4."""
    entries: list[tuple[int, str]] = []
    for idx, block in enumerate(document.blocks):
        if block.block_type != BlockType.HEADING:
            continue
        if skip_opening_h1_index is not None and idx == skip_opening_h1_index:
            continue
        level = max(1, min(6, block.heading_level or 2))
        if level > 4:
            continue
        label = format_heading_text(block).strip()
        if label:
            entries.append((level, label))
    if not entries:
        return ""

    min_level = min(lvl for lvl, _ in entries)
    use_cjk = _has_cjk_text(document.title) or any(_has_cjk_text(lbl) for _, lbl in entries)
    toc_heading = "## 目录" if use_cjk else "## Table of Contents"

    seen: set[str] = set()
    lines = [toc_heading, ""]
    for level, label in entries:
        base_slug = _github_heading_slug(label)
        candidate = base_slug
        suffix = 1
        while candidate in seen:
            candidate = f"{base_slug}-{suffix}"
            suffix += 1
        seen.add(candidate)
        escaped_label = label.replace("[", "\\[").replace("]", "\\]")
        indent = "  " * max(0, level - min_level)
        lines.append(f"{indent}- [{escaped_label}](#{candidate})")
    return "\n".join(lines)


def _privacy_source_id(document: MergedDocument) -> str:
    digest = hashlib.sha256(
        f"{document.job_id}|{document.source_video}".encode()
    ).hexdigest()
    return f"opaque_{digest[:16]}"


def _privacy_frontmatter(document: MergedDocument) -> str:
    view = document.privacy_view
    if view is None:
        return ""
    source = (
        _privacy_source_id(document)
        if view.view_kind == "sanitized"
        else document.source_video
    )
    shareable = "true" if view.shareable_external else "false"
    return (
        "---\n"
        f"privacy_view: {view.view_kind}\n"
        f"policy_fingerprint: {view.policy_fingerprint}\n"
        f"shareable_external: {shareable}\n"
        f"restored: {'true' if view.restored else 'false'}\n"
        f"origin_kind: {view.origin_kind}\n"
        f"source_id: {source}\n"
        "---\n"
    )


def render_markdown(
    document: MergedDocument,
    options: ExportOptions,
    *,
    asset_names: dict[str, str] | None = None,
    mermaid_image_map: Mapping[int, str] | None = None,
    replace_crop_with_mermaid_image: bool = False,
    omit_mermaid_source_when_crop_present: bool = False,
    mermaid_crop_fallback: bool = False,
    include_toc: bool = False,
) -> tuple[str, list[str]]:
    """Render the merged IR to clean GFM, returning ``(text, warnings)``."""
    names = asset_names if asset_names is not None else {}
    image_map = mermaid_image_map or {}
    warnings: list[str] = []
    sections: list[str] = []
    frontmatter = _privacy_frontmatter(document)
    if frontmatter:
        sections.append(frontmatter)

    title = " ".join(document.title.split())
    prepended_title = should_prepend_title(document)
    if prepended_title:
        sections.append(f"# {title}")

    opening_h1_index: int | None = None
    if (
        not prepended_title
        and document.blocks
        and document.blocks[0].block_type == BlockType.HEADING
        and (document.blocks[0].heading_level or 2) == 1
    ):
        opening_h1_index = 0

    toc_section = (
        _build_markdown_toc(document, skip_opening_h1_index=opening_h1_index)
        if include_toc
        else ""
    )
    toc_inserted = False
    if toc_section and prepended_title:
        sections.append(toc_section)
        toc_inserted = True
    elif toc_section and opening_h1_index is None:
        sections.append(toc_section)
        toc_inserted = True

    footnote_index = 0
    for block_index, block in enumerate(document.blocks):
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
            mapped = image_map.get(block_index)
            rendered = _render_figure(
                block,
                options.diagram_mode,
                names,
                warnings,
                mermaid_image=mapped,
                replace_crop_with_mermaid_image=replace_crop_with_mermaid_image,
                omit_mermaid_source_when_crop_present=omit_mermaid_source_when_crop_present,
                mermaid_crop_fallback=mermaid_crop_fallback,
                image_alt=(
                    " ".join(block.text.split())
                    or (block.figure_type or "diagram")
                ),
            )
        elif block.block_type == BlockType.CALLOUT:
            rendered = "\n".join(
                f"> {line}" if line.strip() else ">"
                for line in block.text.strip().splitlines()
            )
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
        if options.include_timestamps:
            note = _timestamp_note(block)
            if note:
                rendered = f"{rendered}\n\n{note}"
        if block.redaction_uncertain:
            rendered = f"{rendered}\n\n{_REDACTION_UNCERTAIN_WARNING}"
        sections.append(rendered)
        if toc_section and not toc_inserted and block_index == opening_h1_index:
            sections.append(toc_section)
            toc_inserted = True

    text = "\n\n".join(section for section in sections if section.strip()).strip()
    return (text + "\n" if text else ""), warnings


def export_markdown(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    source_assets_dir: Path | None = None,
    render_mermaid_svg: bool | None = None,
    mermaid_svg_map: Mapping[int, str] | None = None,
    mermaid_renderer: MermaidRendererFn | None = None,
    sync_source_assets: bool = True,
    include_toc: bool = False,
) -> ExportArtifact:
    """Write ``<title>.md`` plus copied ``assets/`` and return the artifact record."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    if sync_source_assets:
        _synced, asset_warnings = sync_assets(source_assets_dir, output)
        warnings.extend(asset_warnings)

    effective_export_svg = (
        render_mermaid_svg
        if render_mermaid_svg is not None
        else bool(getattr(options, "export_mermaid_svg", False))
    )
    svg_map: Mapping[int, str] | None = (
        dict(mermaid_svg_map) if mermaid_svg_map is not None else None
    )
    if (
        svg_map is None
        and effective_export_svg
        and options.diagram_mode != DiagramMode.CROP
    ):
        _png_unused, svg_map = materialize_mermaid_assets(
            doc,
            output,
            write_png=False,
            write_svg=True,
            renderer=mermaid_renderer,
            warnings=warnings,
        )

    asset_names = _assets_exist(output)
    text, render_warnings = render_markdown(
        doc,
        options,
        asset_names=asset_names,
        mermaid_image_map=svg_map,
        include_toc=include_toc,
    )
    path = output / f"{output_stem(doc)}.md"
    path.write_text(text, encoding="utf-8")
    return ExportArtifact(
        format=ExportFormat.MARKDOWN,
        path=str(path),
        size_bytes=path.stat().st_size,
        engine="native-markdown",
        assets_count=count_assets(output),
        warnings=warnings + render_warnings,
    )


def export_json_ir(doc: MergedDocument, output_dir: Path) -> ExportArtifact:
    """Write the merged document IR as pretty JSON."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"{output_stem(doc)}.ir.json"
    view = doc.privacy_view
    if view is not None and view.view_kind == "sanitized":
        payload = doc.model_dump(mode="json")
        payload["source_video"] = _privacy_source_id(doc)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    else:
        path.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
    return ExportArtifact(
        format=ExportFormat.JSON_IR,
        path=str(path),
        size_bytes=path.stat().st_size,
        engine="native-json",
    )


def write_provenance(doc: MergedDocument, output_dir: Path) -> Path:
    """Write a traceable ``provenance.json`` mapping blocks to source frames."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    view = doc.privacy_view
    source_video = (
        _privacy_source_id(doc)
        if view is not None and view.view_kind == "sanitized"
        else doc.source_video
    )
    payload = {
        "job_id": doc.job_id,
        "title": doc.title,
        "source_video": source_video,
        "privacy_view": (
            {
                "view_kind": view.view_kind,
                "policy_fingerprint": view.policy_fingerprint,
                "restored": view.restored,
                "shareable_external": view.shareable_external,
                "origin_kind": view.origin_kind,
            }
            if view is not None
            else None
        ),
        "detected_mode": str(doc.detected_mode),
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "stats": {
            "blocks": len(doc.blocks),
            "total_keyframes": doc.total_keyframes,
            "total_batches": doc.total_batches,
            "deduplicated_blocks": doc.deduplicated_blocks,
            "healed_boundaries": doc.healed_boundaries,
            "llm_arbitrated_boundaries": doc.llm_arbitrated_boundaries,
        },
        "warnings": doc.warnings,
        "blocks": [
            {
                "index": index,
                "block_id": block.block_id,
                "block_type": str(block.block_type),
                "confidence": block.confidence,
                "provenance": (
                    block.provenance.model_dump(mode="json")
                    if block.provenance is not None
                    else None
                ),
                "figure": {
                    "figure_type": str(block.figure_type) if block.figure_type else None,
                    "bbox": block.figure_bbox.model_dump() if block.figure_bbox else None,
                    "asset_path": block.figure_asset_path,
                    "mermaid": bool(block.mermaid_code),
                },
            }
            for index, block in enumerate(doc.blocks)
        ],
    }
    path = output / "provenance.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
