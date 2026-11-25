"""Clean GitHub-Flavored Markdown, JSON IR, and provenance export."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

from video_scribe.schemas.document_ir import (
    BlockType,
    DiagramMode,
    DocumentBlock,
    MergedDocument,
)
from video_scribe.schemas.export import ExportArtifact, ExportFormat, ExportOptions

_MERMAID_KEYWORDS = {
    "graph",
    "flowchart",
    "sequencediagram",
    "classdiagram",
    "statediagram",
    "statediagram-v2",
    "erdiagram",
    "journey",
    "gantt",
    "pie",
    "quadrantchart",
    "requirementdiagram",
    "gitgraph",
    "c4context",
    "mindmap",
    "timeline",
    "zenuml",
    "sankey-beta",
    "xychart-beta",
    "block-beta",
    "packet-beta",
    "architecture-beta",
    "kanban",
    "radar-beta",
    "treemap-beta",
}
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_INVALID_STEM_RE = re.compile(r"[^\w.-]+")
_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def output_stem(document: MergedDocument) -> str:
    """Stable, filesystem-safe output stem derived from the document title."""
    candidate = document.title.strip() or Path(document.source_video).stem or "document"
    slug = _INVALID_STEM_RE.sub("-", candidate).strip("-._")
    slug = slug[:60].rstrip("-._").lower() or "document"
    base, separator, suffix = slug.partition(".")
    if base in _WINDOWS_RESERVED_STEMS:
        slug = f"{base}_doc{separator}{suffix}"
        slug = slug[:60].rstrip("-._") or "document"
    return slug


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
    numbered_text = (
        f"{first_heading.heading_numbering.strip()} {heading_text}"
        if first_heading.heading_numbering
        else heading_text
    )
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


def _is_valid_mermaid(code: str | None) -> bool:
    if not code:
        return False
    stripped = code.strip()
    if len(stripped) < 8 or len(stripped) > 50_000:
        return False
    first_line = stripped.splitlines()[0].strip()
    token = first_line.split()[0].rstrip(";:").lower()
    return token in _MERMAID_KEYWORDS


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
) -> str:
    link = _asset_link(block, asset_names)
    caption = " ".join(block.text.split())
    valid_mermaid = _is_valid_mermaid(block.mermaid_code)
    alt = caption.replace("]", ")").replace("[", "(") or block.figure_type or "Figure"

    mermaid_part = f"```mermaid\n{(block.mermaid_code or '').strip()}\n```" if valid_mermaid else ""
    image_part = f"![{alt}]({link})" if link else ""
    parts: list[str] = []

    if mode == DiagramMode.MERMAID:
        if valid_mermaid:
            parts.append(mermaid_part)
        elif image_part:
            parts.append(image_part)
            warnings.append(f"Figure {block.block_id or '(unnamed)'}: invalid Mermaid, used crop")
        else:
            parts.append(f"*[Figure unavailable: {alt}]*")
    elif mode == DiagramMode.CROP:
        if image_part:
            parts.append(image_part)
        elif valid_mermaid:
            parts.append(mermaid_part)
            warnings.append(f"Figure {block.block_id or '(unnamed)'}: crop missing, used Mermaid")
        else:
            parts.append(f"*[Figure unavailable: {alt}]*")
    else:  # HYBRID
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


def render_markdown(
    document: MergedDocument,
    options: ExportOptions,
    *,
    asset_names: dict[str, str] | None = None,
) -> tuple[str, list[str]]:
    """Render the merged IR to clean GFM, returning ``(text, warnings)``."""
    names = asset_names if asset_names is not None else {}
    warnings: list[str] = []
    sections: list[str] = []

    title = " ".join(document.title.split())
    if should_prepend_title(document):
        sections.append(f"# {title}")

    footnote_index = 0
    for block in document.blocks:
        rendered = ""
        if block.block_type == BlockType.HEADING:
            level = max(1, min(6, block.heading_level or 2))
            prefix = f"{block.heading_numbering} " if block.heading_numbering else ""
            rendered = f"{'#' * level} {prefix}{block.text.strip()}"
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
            rendered = _render_figure(block, options.diagram_mode, names, warnings)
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
        sections.append(rendered)

    text = "\n\n".join(section for section in sections if section.strip()).strip()
    return (text + "\n" if text else ""), warnings


def export_markdown(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    source_assets_dir: Path | None = None,
) -> ExportArtifact:
    """Write ``<title>.md`` plus copied ``assets/`` and return the artifact record."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    assets_count, asset_warnings = sync_assets(source_assets_dir, output)
    asset_names = _assets_exist(output)
    text, render_warnings = render_markdown(doc, options, asset_names=asset_names)
    path = output / f"{output_stem(doc)}.md"
    path.write_text(text, encoding="utf-8")
    return ExportArtifact(
        format=ExportFormat.MARKDOWN,
        path=str(path),
        size_bytes=path.stat().st_size,
        engine="native-markdown",
        assets_count=assets_count,
        warnings=asset_warnings + render_warnings,
    )


def export_json_ir(doc: MergedDocument, output_dir: Path) -> ExportArtifact:
    """Write the merged document IR as pretty JSON."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"{output_stem(doc)}.ir.json"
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
    payload = {
        "job_id": doc.job_id,
        "title": doc.title,
        "source_video": doc.source_video,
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
