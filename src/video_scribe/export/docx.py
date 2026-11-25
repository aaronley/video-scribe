"""Word export: Pandoc (native OMML equations) with a python-docx fallback."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from docx import Document as DocxDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from video_scribe.export.markdown import (
    _assets_exist,
    _is_valid_mermaid,
    _render_list,
    output_stem,
    render_markdown,
    should_prepend_title,
    sync_assets,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DiagramMode,
    DocumentBlock,
    MergedDocument,
)
from video_scribe.schemas.export import ExportArtifact, ExportFormat, ExportOptions

_PANDOC_TIMEOUT_SEC = 300.0
_PANDOC_FORMAT = "markdown+tex_math_dollars+pipe_tables+fenced_code_blocks"
_LIST_MARKER_RE = re.compile(r"^(?:(?P<number>\d{1,3})[.)]|[-*+•·–—])\s+")
_FOOTNOTE_DEF_RE = re.compile(r"^\[\^(?P<num>\d+)\]:\s*(?P<body>.+)$")
_SUPERSCRIPT_MAP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


def _prepare_pandoc_markdown(text: str) -> str:
    """Ensure Markdown footnotes survive Pandoc docx conversion.

    Pandoc drops ``[^N]: ...`` definitions that have no ``[^N]`` citation in the
    document body. For each unreferenced footnote definition:
    - If the matching Unicode superscript (e.g. ``¹``) appears in the body, link
      it to ``[^N]`` so Word generates a native bottom-of-page footnote.
    - Otherwise render the definition as a visible italicized note paragraph so
      the footnote text is never silently lost.
    """
    lines = text.splitlines()
    def_indices: dict[int, tuple[int, str]] = {}
    for idx, line in enumerate(lines):
        match = _FOOTNOTE_DEF_RE.match(line)
        if match:
            def_indices[idx] = (int(match.group("num")), match.group("body"))

    if not def_indices:
        return text

    body_text = "\n".join(line for idx, line in enumerate(lines) if idx not in def_indices)
    linked_superscripts: dict[str, int] = {}
    fallback_defs: set[int] = set()

    for idx, (num, _body) in def_indices.items():
        if re.search(rf"\[\^{num}\](?!:)", body_text):
            continue
        sup = str(num).translate(_SUPERSCRIPT_MAP)
        if sup in body_text:
            linked_superscripts[sup] = num
        else:
            fallback_defs.add(idx)

    if not linked_superscripts and not fallback_defs:
        return text

    updated_lines: list[str] = []
    in_fence = False
    for idx, line in enumerate(lines):
        if idx in def_indices:
            num, body = def_indices[idx]
            if idx in fallback_defs:
                updated_lines.append(f"*[{num}] {body}*")
            else:
                sup = str(num).translate(_SUPERSCRIPT_MAP)
                cleaned = body
                if sup in linked_superscripts and cleaned.startswith(sup):
                    cleaned = cleaned[len(sup) :].lstrip()
                updated_lines.append(f"[^{num}]: {cleaned}")
            continue

        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            updated_lines.append(line)
            continue

        if not in_fence and linked_superscripts:
            new_line = line
            for sup, num in linked_superscripts.items():
                if sup in new_line:
                    new_line = new_line.replace(sup, f"[^{num}]")
            updated_lines.append(new_line)
        else:
            updated_lines.append(line)

    trailing = "\n" if text.endswith("\n") else ""
    return "\n".join(updated_lines) + trailing


def _pandoc_executable() -> str | None:
    return shutil.which("pandoc")


def _write_pandoc_input(
    document: MergedDocument,
    options: ExportOptions,
    output: Path,
    warnings: list[str],
) -> Path:
    asset_names = _assets_exist(output)
    text, markdown_warnings = render_markdown(document, options, asset_names=asset_names)
    warnings.extend(markdown_warnings)
    prepared = _prepare_pandoc_markdown(text)
    path = output / f".{output_stem(document)}.pandoc-input.md"
    path.write_text(prepared, encoding="utf-8")
    return path


def _run_pandoc(
    pandoc: str,
    markdown_path: Path,
    target: Path,
    output: Path,
    options: ExportOptions,
    warnings: list[str],
) -> bool:
    resource_paths = [str(output), str(output / "assets"), str(markdown_path.parent)]
    command = [
        pandoc,
        str(markdown_path),
        "-f",
        _PANDOC_FORMAT,
        "-t",
        "docx",
        "-o",
        str(target),
        f"--resource-path={os.pathsep.join(resource_paths)}",
    ]
    if options.docx_reference_path:
        reference = Path(options.docx_reference_path)
        if reference.is_file():
            command += ["--reference-doc", str(reference)]
        else:
            warnings.append(f"Reference doc not found, ignoring: {reference}")
    completed = subprocess.run(
        command,
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=_PANDOC_TIMEOUT_SEC,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        warnings.append(
            "Pandoc failed: " + (detail[-1] if detail else f"exit {completed.returncode}")
        )
        return False
    return target.is_file()


def _configure_styles(document: DocxDocument) -> None:
    normal = document.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    try:
        normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    except Exception:  # pragma: no cover - style XML differs across templates
        pass


def _resolve_figure_path(
    block: DocumentBlock,
    output: Path,
    source_assets_dir: Path | None,
) -> Path | None:
    raw = (block.figure_asset_path or "").strip()
    if not raw:
        return None
    relative = raw.replace("\\", "/")
    name = Path(relative).name
    candidates = [output / relative, output / "assets" / name]
    if source_assets_dir is not None:
        candidates += [Path(source_assets_dir) / relative, Path(source_assets_dir) / name]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _add_code(document: DocxDocument, block: DocumentBlock) -> None:
    paragraph = document.add_paragraph(style="No Spacing")
    paragraph.paragraph_format.left_indent = Inches(0.2)
    run = paragraph.add_run()
    run.font.name = "Consolas"
    run.font.size = Pt(9)
    lines = block.text.rstrip("\n").split("\n")
    for index, line in enumerate(lines):
        if index:
            run.add_break()
        run.add_text(line)


def _add_table(document: DocxDocument, block: DocumentBlock) -> None:
    rows = [list(row) for row in block.table_rows]
    width = max([len(block.table_headers), *(len(row) for row in rows)], default=0)
    if width == 0:
        document.add_paragraph(block.text)
        return
    headers = list(block.table_headers) + [""] * (width - len(block.table_headers))
    table = document.add_table(rows=1, cols=width)
    try:
        table.style = "Table Grid"
    except KeyError:  # pragma: no cover - minimal document template
        pass
    for column, header in enumerate(headers):
        cell = table.rows[0].cells[column]
        cell.text = header
        if cell.paragraphs and cell.paragraphs[0].runs:
            cell.paragraphs[0].runs[0].font.bold = True
    for row in rows:
        padded = row + [""] * (width - len(row))
        cells = table.add_row().cells
        for column, value in enumerate(padded[:width]):
            cells[column].text = value


def _add_figure(
    document: DocxDocument,
    block: DocumentBlock,
    options: ExportOptions,
    output: Path,
    source_assets_dir: Path | None,
    warnings: list[str],
) -> None:
    image_path = _resolve_figure_path(block, output, source_assets_dir)
    valid_mermaid = _is_valid_mermaid(block.mermaid_code)
    caption = " ".join(block.text.split())

    show_mermaid = valid_mermaid and options.diagram_mode in {
        DiagramMode.HYBRID,
        DiagramMode.MERMAID,
    }
    show_image = image_path is not None and options.diagram_mode in {
        DiagramMode.HYBRID,
        DiagramMode.CROP,
    }
    if options.diagram_mode == DiagramMode.MERMAID and not valid_mermaid:
        show_image = image_path is not None
        if show_image:
            warnings.append(
                f"Figure {block.block_id or '(unnamed)'}: invalid Mermaid, embedded crop instead"
            )
    if options.diagram_mode == DiagramMode.CROP and not show_image and valid_mermaid:
        show_mermaid = True
        warnings.append(
            f"Figure {block.block_id or '(unnamed)'}: crop missing, rendered Mermaid source"
        )

    if show_mermaid:
        label = document.add_paragraph()
        label_run = label.add_run(f"Mermaid source ({block.figure_type or 'diagram'})")
        label_run.bold = True
        mermaid_block = DocumentBlock(
            block_type=BlockType.CODE,
            text=(block.mermaid_code or "").strip(),
            code_language="mermaid",
        )
        _add_code(document, mermaid_block)
    if show_image and image_path is not None:
        try:
            document.add_picture(str(image_path), width=Inches(6.0))
        except Exception as exc:
            warnings.append(
                f"Figure {block.block_id or '(unnamed)'}: could not embed image "
                f"({exc.__class__.__name__})"
            )
            document.add_paragraph(f"[Figure unavailable: {image_path.name}]")
    elif not show_mermaid:
        document.add_paragraph(f"[Figure unavailable: {caption or block.figure_type or 'figure'}]")

    if caption:
        paragraph = document.add_paragraph(caption)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for run in paragraph.runs:
            run.italic = True
            run.font.size = Pt(9)


def _add_small_note(document: DocxDocument, text: str) -> None:
    paragraph = document.add_paragraph()
    run = paragraph.add_run(text)
    run.italic = True
    run.font.size = Pt(8)
    run.font.color.rgb = RGBColor(0x66, 0x66, 0x66)


def _build_python_docx(
    document_ir: MergedDocument,
    target: Path,
    options: ExportOptions,
    output: Path,
    source_assets_dir: Path | None,
    warnings: list[str],
) -> None:
    document = DocxDocument()
    _configure_styles(document)

    title = " ".join(document_ir.title.split())
    if should_prepend_title(document_ir):
        document.add_heading(title, level=1)

    footnote_index = 0
    for block in document_ir.blocks:
        if block.block_type == BlockType.HEADING:
            level = max(1, min(6, block.heading_level or 2))
            prefix = f"{block.heading_numbering} " if block.heading_numbering else ""
            document.add_heading(f"{prefix}{block.text.strip()}", level=level)
        elif block.block_type == BlockType.PARAGRAPH:
            document.add_paragraph(block.text.strip())
        elif block.block_type == BlockType.LIST:
            for line in _render_list(block.text).splitlines():
                body = line.strip()
                if not body:
                    continue
                marker = _LIST_MARKER_RE.match(body)
                numeric = bool(marker and marker.group("number"))
                if marker is not None:
                    body = body[marker.end() :].strip()
                if not body:
                    continue
                document.add_paragraph(
                    body, style="List Number" if numeric else "List Bullet"
                )
        elif block.block_type == BlockType.TABLE:
            _add_table(document, block)
        elif block.block_type == BlockType.CODE:
            _add_code(document, block)
        elif block.block_type == BlockType.EQUATION:
            expression = block.text.strip()
            if len(expression) >= 4 and expression.startswith("$$") and expression.endswith("$$"):
                expression = expression[2:-2].strip()
            elif len(expression) >= 2 and expression.startswith("$") and expression.endswith("$"):
                expression = expression[1:-1].strip()
            paragraph = document.add_paragraph()
            if block.equation_display:
                paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = paragraph.add_run(expression)
            run.font.name = "Cambria Math"
            run.italic = True
        elif block.block_type == BlockType.FIGURE:
            _add_figure(document, block, options, output, source_assets_dir, warnings)
        elif block.block_type == BlockType.CALLOUT:
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.left_indent = Inches(0.25)
            run = paragraph.add_run(f"Note: {block.text.strip()}")
            run.italic = True
        elif block.block_type == BlockType.FOOTNOTE:
            footnote_index += 1
            paragraph = document.add_paragraph()
            run = paragraph.add_run(f"{footnote_index}. {block.text.strip()}")
            run.font.size = Pt(8)

        if options.include_timestamps and block.provenance is not None:
            _add_small_note(
                document,
                f"t={block.provenance.timestamp_start:.2f}s "
                f"frames={','.join(block.provenance.frame_ids[:3])}",
            )

    document.save(str(target))


def export_docx(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    markdown_path: Path | None = None,
    source_assets_dir: Path | None = None,
) -> ExportArtifact:
    """Export Word, preferring Pandoc when available and falling back to python-docx."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    assets_count, warnings = sync_assets(source_assets_dir, output)
    target = output / f"{output_stem(doc)}.docx"
    pandoc = _pandoc_executable()

    if options.prefer_pandoc and pandoc is not None:
        temporary_input: Path | None = None
        try:
            if markdown_path is not None and Path(markdown_path).is_file():
                raw_markdown = Path(markdown_path).read_text(encoding="utf-8")
                prepared_markdown = _prepare_pandoc_markdown(raw_markdown)
                if prepared_markdown != raw_markdown:
                    pandoc_input = output / f".{output_stem(doc)}.pandoc-input.md"
                    pandoc_input.write_text(prepared_markdown, encoding="utf-8")
                    temporary_input = pandoc_input
                else:
                    pandoc_input = Path(markdown_path)
            else:
                pandoc_input = _write_pandoc_input(doc, options, output, warnings)
                temporary_input = pandoc_input
            if _run_pandoc(pandoc, pandoc_input, target, output, options, warnings):
                return ExportArtifact(
                    format=ExportFormat.DOCX,
                    path=str(target),
                    size_bytes=target.stat().st_size,
                    engine="pandoc",
                    assets_count=assets_count,
                    warnings=warnings,
                )
        except Exception as exc:
            warnings.append(
                f"Pandoc invocation failed ({exc.__class__.__name__}); using python-docx"
            )
        finally:
            if temporary_input is not None:
                temporary_input.unlink(missing_ok=True)

    target.unlink(missing_ok=True)
    if pandoc is None and options.prefer_pandoc:
        warnings.append("Pandoc not found on PATH; using python-docx fallback")
    _build_python_docx(doc, target, options, output, source_assets_dir, warnings)
    return ExportArtifact(
        format=ExportFormat.DOCX,
        path=str(target),
        size_bytes=target.stat().st_size,
        engine="python-docx",
        assets_count=assets_count,
        warnings=warnings,
    )
