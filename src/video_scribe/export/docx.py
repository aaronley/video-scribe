"""Word export: Pandoc (native OMML equations) with a python-docx fallback."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from docx import Document as DocxDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from PIL import Image

from video_scribe.export.markdown import (
    _assets_exist,
    _is_valid_mermaid,
    _render_list,
    count_assets,
    output_stem,
    render_markdown,
    should_prepend_title,
    sync_assets,
)
from video_scribe.export.mermaid_render import (
    MermaidRendererFn,
    materialize_mermaid_assets,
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
_SUPERSCRIPT_CHARS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
_SUPERSCRIPT_RUN_RE = re.compile(
    rf"(?<![{_SUPERSCRIPT_CHARS}])([{_SUPERSCRIPT_CHARS}]+)(?![{_SUPERSCRIPT_CHARS}])"
)
_MASK_CHAR = "\x00"


def _fence_opening(line: str) -> tuple[str, int] | None:
    stripped = line.lstrip(" \t")
    if not stripped or stripped[0] not in "`~":
        return None
    fence_char = stripped[0]
    run = len(stripped) - len(stripped.lstrip(fence_char))
    if run < 3:
        return None
    return fence_char, run


def _fence_closes(line: str, fence_char: str, fence_length: int) -> bool:
    stripped = line.strip()
    if len(stripped) < fence_length or stripped[0] != fence_char:
        return False
    run = len(stripped) - len(stripped.lstrip(fence_char))
    return run >= fence_length and not stripped.strip(fence_char)


def _mask_range(protected: list[bool], start: int, end: int) -> None:
    for position in range(start, min(end, len(protected))):
        protected[position] = True


def _mask_inline_code(chars: list[str], protected: list[bool]) -> None:
    index = 0
    while index < len(chars):
        if chars[index] != "`":
            index += 1
            continue
        run = 1
        while index + run < len(chars) and chars[index + run] == "`":
            run += 1
        search = index + run
        closing = -1
        while search < len(chars):
            if chars[search] != "`":
                search += 1
                continue
            close_run = 1
            while search + close_run < len(chars) and chars[search + close_run] == "`":
                close_run += 1
            if close_run == run:
                closing = search
                break
            search += close_run
        if closing == -1:
            _mask_range(protected, index, len(chars))
            break
        _mask_range(protected, index, closing + run)
        index = closing + run


def _find_unprotected(
    chars: list[str], protected: list[bool], token: str, start: int
) -> int:
    width = len(token)
    for position in range(start, len(chars) - width + 1):
        if any(protected[position : position + width]):
            continue
        if "".join(chars[position : position + width]) == token:
            return position
    return -1


def _line_segments(chars: list[str], protected: list[bool]) -> list[tuple[str, bool]]:
    segments: list[tuple[str, bool]] = []
    start = 0
    for position in range(1, len(chars) + 1):
        if position == len(chars) or protected[position] != protected[start]:
            segments.append(("".join(chars[start:position]), protected[start]))
            start = position
    return segments


def _is_backslash_escaped(chars: list[str], position: int) -> bool:
    """True when ``chars[position]`` is preceded by an odd number of backslashes."""
    backslashes = 0
    cursor = position - 1
    while cursor >= 0 and chars[cursor] == "\\":
        backslashes += 1
        cursor -= 1
    return backslashes % 2 == 1


def _protect_line(
    line: str, display_masks: list[tuple[int, int]]
) -> list[tuple[str, bool]]:
    chars = list(line)
    protected = [False] * len(chars)
    _mask_inline_code(chars, protected)
    for start, end in display_masks:
        _mask_range(protected, start, end)

    dollar_positions = [
        position
        for position, char in enumerate(chars)
        if char == "$"
        and not protected[position]
        and not _is_backslash_escaped(chars, position)
    ]
    index = 0
    while index < len(dollar_positions):
        opening = dollar_positions[index]
        # Pandoc tex_math_dollars: "$ must not be followed by whitespace".
        if opening + 1 >= len(chars) or chars[opening + 1].isspace():
            index += 1
            continue
        closing_index: int | None = None
        for candidate_index in range(index + 1, len(dollar_positions)):
            candidate = dollar_positions[candidate_index]
            # Closing "$ must not be preceded by whitespace and must not be
            # followed by an ASCII digit (which marks a currency span like $5-$10).
            if candidate == 0 or chars[candidate - 1].isspace():
                continue
            following = chars[candidate + 1] if candidate + 1 < len(chars) else ""
            if following in "0123456789" or following == "$":
                continue
            closing_index = candidate_index
            break
        if closing_index is None:
            index += 1
            continue
        _mask_range(protected, opening, dollar_positions[closing_index] + 1)
        index = closing_index + 1
    return _line_segments(chars, protected)


def _scan_display_masks(
    lines: list[str], is_fence: list[bool], def_lines: set[int]
) -> dict[int, list[tuple[int, int]]]:
    """Pair ``$$`` delimiters globally; leave an unmatched ``$$`` as literal text."""
    masks: dict[int, list[tuple[int, int]]] = {index: [] for index in range(len(lines))}
    opening: tuple[int, int] | None = None
    for index, line in enumerate(lines):
        if not line.strip():
            # A stray/unclosed ``$$`` must not pair across a paragraph break.
            opening = None
            continue
        if is_fence[index] or index in def_lines:
            continue
        chars = list(line)
        protected = [False] * len(chars)
        _mask_inline_code(chars, protected)
        cursor = 0
        while True:
            position = _find_unprotected(chars, protected, "$$", cursor)
            if position == -1:
                break
            if opening is None:
                opening = (index, position)
            else:
                open_line, open_position = opening
                if open_line == index:
                    masks[index].append((open_position, position + 2))
                else:
                    masks[open_line].append((open_position, len(lines[open_line])))
                    for middle in range(open_line + 1, index):
                        masks[middle].append((0, len(lines[middle])))
                    masks[index].append((0, position + 2))
                opening = None
            cursor = position + 2
    if opening is not None:
        open_line, open_position = opening
        masks[open_line].append((open_position, open_position + 2))
    return masks


def _escape_note_text(value: str) -> str:
    return value.replace("*", r"\*").replace("_", r"\_")


def _prepare_pandoc_markdown(text: str) -> str:
    """Ensure Markdown footnotes survive Pandoc docx conversion.

    Pandoc drops ``[^N]: ...`` definitions that have no ``[^N]`` citation in the
    document body. For each unreferenced footnote definition:
    - If the exact matching Unicode superscript run (e.g. ``¹`` but never ``¹``
      inside ``¹⁰``) appears in prose, link it to ``[^N]`` so Word generates a
      native bottom-of-page footnote.
    - Otherwise render the definition as a visible plain note paragraph so the
      footnote text is never silently lost.

    Fenced code blocks (with exact fence character and length), inline code
    spans, and LaTeX math are masked before citations and superscripts are
    scanned or rewritten.
    """
    lines = text.splitlines()
    if not lines:
        return text

    is_fence = [False] * len(lines)
    in_fence = False
    fence_char = ""
    fence_length = 0
    for index, line in enumerate(lines):
        if in_fence:
            is_fence[index] = True
            if _fence_closes(line, fence_char, fence_length):
                in_fence = False
            continue
        opening = _fence_opening(line)
        if opening is not None:
            in_fence = True
            fence_char, fence_length = opening
            is_fence[index] = True

    defs: dict[int, tuple[int, list[str], int]] = {}
    index = 0
    while index < len(lines):
        if is_fence[index]:
            index += 1
            continue
        match = _FOOTNOTE_DEF_RE.match(lines[index])
        if match is None:
            index += 1
            continue
        number = int(match.group("num"))
        body_parts = [match.group("body")]
        final = index
        scan = index + 1
        while scan < len(lines) and not is_fence[scan]:
            continuation = lines[scan]
            if _FOOTNOTE_DEF_RE.match(continuation):
                break
            if not continuation.strip():
                lookahead = scan + 1
                while lookahead < len(lines) and not lines[lookahead].strip():
                    lookahead += 1
                indented_continuation = (
                    lookahead < len(lines)
                    and not is_fence[lookahead]
                    and _FOOTNOTE_DEF_RE.match(lines[lookahead]) is None
                    and (
                        lines[lookahead].startswith("    ")
                        or lines[lookahead].startswith("\t")
                    )
                )
                if not indented_continuation:
                    break
                body_parts.append("")
                final = lookahead - 1
                scan = lookahead
                continue
            if continuation.startswith("    ") or continuation.startswith("\t"):
                body_parts.append(continuation.strip())
                final = scan
                scan += 1
                continue
            break
        defs[index] = (number, body_parts, final)
        index = final + 1

    def_lines = {
        position
        for start, (_, _, end) in defs.items()
        for position in range(start, end + 1)
    }

    display_masks = _scan_display_masks(lines, is_fence, def_lines)

    segments_by_line: list[list[tuple[str, bool]]] = []
    masked_lines: list[str] = []
    for position, line in enumerate(lines):
        if is_fence[position]:
            segments_by_line.append([(line, True)])
            masked_lines.append(_MASK_CHAR)
            continue
        if position in def_lines:
            segments_by_line.append([])
            masked_lines.append("")
            continue
        segments = _protect_line(line, display_masks[position])
        segments_by_line.append(segments)
        masked_lines.append(
            "".join(_MASK_CHAR if protected else content for content, protected in segments)
        )

    prose = "\n".join(masked_lines)
    superscript_runs = set(_SUPERSCRIPT_RUN_RE.findall(prose))
    linked_superscripts: dict[str, int] = {}
    fallback_numbers: set[int] = set()
    for number, _, _ in defs.values():
        if re.search(rf"\[\^{number}\](?!:)", prose):
            continue
        superscript = str(number).translate(_SUPERSCRIPT_MAP)
        if superscript in superscript_runs:
            linked_superscripts[superscript] = number
        else:
            fallback_numbers.add(number)

    def replace_superscripts(match: re.Match[str]) -> str:
        run = match.group(1)
        number = linked_superscripts.get(run)
        return f"[^{number}]" if number is not None else run

    output: list[str] = []
    index = 0
    while index < len(lines):
        if index in defs:
            number, body_parts, final = defs[index]
            if number in fallback_numbers:
                body = " ".join(
                    _escape_note_text(part) for part in body_parts if part
                )
                output.append(f"[{number}] {body}")
            else:
                superscript = str(number).translate(_SUPERSCRIPT_MAP)
                first = body_parts[0]
                if first.startswith(superscript):
                    first = first[len(superscript) :].lstrip()
                output.append(f"[^{number}]: {first}")
                for part in body_parts[1:]:
                    output.append(f"    {part}" if part else "")
            index = final + 1
            continue
        if is_fence[index]:
            output.append(lines[index])
        else:
            output.append(
                "".join(
                    content
                    if protected
                    else _SUPERSCRIPT_RUN_RE.sub(replace_superscripts, content)
                    for content, protected in segments_by_line[index]
                )
            )
        index += 1

    trailing = "\n" if text.endswith("\n") else ""
    return "\n".join(output) + trailing


def _pandoc_executable() -> str | None:
    return shutil.which("pandoc")


def _write_pandoc_input(
    document: MergedDocument,
    options: ExportOptions,
    output: Path,
    warnings: list[str],
    *,
    mermaid_png_map: Mapping[int, str] | None = None,
    render_mermaid: bool = False,
) -> Path:
    asset_names = _assets_exist(output)
    text, markdown_warnings = render_markdown(
        document,
        options,
        asset_names=asset_names,
        mermaid_image_map=mermaid_png_map,
        replace_crop_with_mermaid_image=True,
        omit_mermaid_source_when_crop_present=render_mermaid,
        mermaid_crop_fallback=True,
    )
    warnings.extend(markdown_warnings)
    prepared = _prepare_pandoc_markdown(text)
    path = output / f".{output_stem(document)}.pandoc-input.md"
    path.write_text(prepared, encoding="utf-8")
    return path


def _needs_dedicated_pandoc_input(
    document: MergedDocument,
    options: ExportOptions,
    *,
    effective_export_svg: bool,
    effective_render_mermaid: bool,
    mermaid_png_map: Mapping[int, str] | None,
) -> bool:
    """True when a ``.docx``-specific Pandoc input must be generated.

    Reusing a Markdown export that may contain ``.svg`` links or raw Mermaid
    source would leak non-embeddable content into Word, so any Mermaid-bearing
    document outside ``crop`` mode is always rebuilt from the IR, regardless of
    whether interactive Mermaid rendering is currently enabled.
    """
    if mermaid_png_map:
        return True
    if options.diagram_mode == DiagramMode.CROP:
        return False
    if effective_export_svg:
        return True
    return any(
        block.block_type == BlockType.FIGURE and _is_valid_mermaid(block.mermaid_code)
        for block in document.blocks
    )


def _fit_image_inches(
    image_path: Path,
    *,
    max_width_in: float = 6.0,
    max_height_in: float = 7.5,
) -> tuple[float, float] | None:
    """Fit an image into Word's printable box while preserving aspect ratio."""
    try:
        with Image.open(image_path) as image:
            width_px, height_px = image.size
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    if width_px <= 0 or height_px <= 0:
        return None
    aspect = width_px / height_px
    width_in = max_width_in
    height_in = width_in / aspect
    if height_in > max_height_in:
        height_in = max_height_in
        width_in = height_in * aspect
    return width_in, height_in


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
    *,
    mermaid_png: str | None = None,
    render_mermaid: bool = False,
) -> None:
    image_path = _resolve_figure_path(block, output, source_assets_dir)
    valid_mermaid = _is_valid_mermaid(block.mermaid_code)
    caption = " ".join(block.text.split())
    label = block.block_id or "(unnamed)"
    mode = options.diagram_mode
    rendered_path = (
        Path(mermaid_png)
        if mermaid_png and Path(mermaid_png).is_absolute()
        else (output / mermaid_png if mermaid_png else None)
    )
    if rendered_path is not None and not rendered_path.is_file():
        rendered_path = None

    embed_path: Path | None = None
    show_mermaid = False

    if mode == DiagramMode.CROP:
        if image_path is not None:
            embed_path = image_path
        elif valid_mermaid:
            show_mermaid = True
            warnings.append(f"Figure {label}: crop missing, rendered Mermaid source")
    elif rendered_path is not None and valid_mermaid:
        embed_path = rendered_path
    elif valid_mermaid and mode == DiagramMode.MERMAID:
        if image_path is not None:
            embed_path = image_path
            warnings.append(
                f"Figure {label}: Mermaid rendering unavailable or disabled, "
                "embedded crop instead"
            )
        else:
            show_mermaid = True
            warnings.append(
                f"Figure {label}: Mermaid rendering unavailable or disabled, "
                "kept Mermaid source"
            )
    elif valid_mermaid:  # HYBRID
        if render_mermaid:
            if image_path is not None:
                embed_path = image_path
                warnings.append(
                    f"Figure {label}: Mermaid render unavailable, embedded crop instead"
                )
            else:
                show_mermaid = True
                warnings.append(
                    f"Figure {label}: Mermaid render unavailable, kept Mermaid source"
                )
        else:
            show_mermaid = True
            embed_path = image_path
    else:
        embed_path = image_path
        if mode == DiagramMode.MERMAID and image_path is not None:
            warnings.append(
                f"Figure {label}: invalid Mermaid, embedded crop instead"
            )

    if show_mermaid:
        label_paragraph = document.add_paragraph()
        label_run = label_paragraph.add_run(f"Mermaid source ({block.figure_type or 'diagram'})")
        label_run.bold = True
        mermaid_block = DocumentBlock(
            block_type=BlockType.CODE,
            text=(block.mermaid_code or "").strip(),
            code_language="mermaid",
        )
        _add_code(document, mermaid_block)
    if embed_path is not None:
        try:
            fitted = _fit_image_inches(embed_path)
            if fitted is not None:
                width_in, height_in = fitted
                document.add_picture(
                    str(embed_path),
                    width=Inches(width_in),
                    height=Inches(height_in),
                )
            else:
                document.add_picture(str(embed_path), width=Inches(6.0))
        except Exception as exc:
            warnings.append(
                f"Figure {label}: could not embed image "
                f"({exc.__class__.__name__})"
            )
            document.add_paragraph(f"[Figure unavailable: {embed_path.name}]")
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
    *,
    mermaid_png_map: Mapping[int, str] | None = None,
    render_mermaid: bool = False,
) -> None:
    document = DocxDocument()
    _configure_styles(document)

    title = " ".join(document_ir.title.split())
    if should_prepend_title(document_ir):
        document.add_heading(title, level=1)

    png_map = mermaid_png_map or {}
    footnote_index = 0
    for block_index, block in enumerate(document_ir.blocks):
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
            _add_figure(
                document,
                block,
                options,
                output,
                source_assets_dir,
                warnings,
                mermaid_png=png_map.get(block_index),
                render_mermaid=render_mermaid,
            )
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
    render_mermaid: bool | None = None,
    mermaid_png_map: Mapping[int, str] | None = None,
    mermaid_renderer: MermaidRendererFn | None = None,
    sync_source_assets: bool = True,
) -> ExportArtifact:
    """Export Word, preferring Pandoc when available and falling back to python-docx."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    if sync_source_assets:
        _synced, asset_warnings = sync_assets(source_assets_dir, output)
        warnings.extend(asset_warnings)

    effective_render_mermaid = (
        render_mermaid
        if render_mermaid is not None
        else bool(getattr(options, "render_mermaid_for_docx", True))
    )
    effective_export_svg = bool(getattr(options, "export_mermaid_svg", False))
    png_map: Mapping[int, str] | None = (
        dict(mermaid_png_map) if mermaid_png_map is not None else None
    )
    if (
        png_map is None
        and effective_render_mermaid
        and options.diagram_mode != DiagramMode.CROP
    ):
        png_map, _materialize_warnings = materialize_mermaid_assets(
            doc,
            output,
            write_png=True,
            write_svg=False,
            renderer=mermaid_renderer,
            warnings=warnings,
        )

    target = output / f"{output_stem(doc)}.docx"
    pandoc = _pandoc_executable()
    dedicated_input = _needs_dedicated_pandoc_input(
        doc,
        options,
        effective_export_svg=effective_export_svg,
        effective_render_mermaid=effective_render_mermaid,
        mermaid_png_map=png_map,
    )

    if options.prefer_pandoc and pandoc is not None:
        temporary_input: Path | None = None
        try:
            if (
                not dedicated_input
                and markdown_path is not None
                and Path(markdown_path).is_file()
            ):
                raw_markdown = Path(markdown_path).read_text(encoding="utf-8")
                prepared_markdown = _prepare_pandoc_markdown(raw_markdown)
                if prepared_markdown != raw_markdown:
                    pandoc_input = output / f".{output_stem(doc)}.pandoc-input.md"
                    pandoc_input.write_text(prepared_markdown, encoding="utf-8")
                    temporary_input = pandoc_input
                else:
                    pandoc_input = Path(markdown_path)
            else:
                pandoc_input = _write_pandoc_input(
                    doc,
                    options,
                    output,
                    warnings,
                    mermaid_png_map=png_map,
                    render_mermaid=effective_render_mermaid,
                )
                temporary_input = pandoc_input
            if _run_pandoc(pandoc, pandoc_input, target, output, options, warnings):
                return ExportArtifact(
                    format=ExportFormat.DOCX,
                    path=str(target),
                    size_bytes=target.stat().st_size,
                    engine="pandoc",
                    assets_count=count_assets(output),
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
    _build_python_docx(
        doc,
        target,
        options,
        output,
        source_assets_dir,
        warnings,
        mermaid_png_map=png_map,
        render_mermaid=effective_render_mermaid,
    )
    return ExportArtifact(
        format=ExportFormat.DOCX,
        path=str(target),
        size_bytes=target.stat().st_size,
        engine="python-docx",
        assets_count=count_assets(output),
        warnings=warnings,
    )
