"""Word export: Pandoc (native OMML equations) with a python-docx fallback."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import zipfile
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from docx import Document as DocxDocument

if TYPE_CHECKING:
    from docx.document import Document as _DocxDocumentType
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from lxml import etree
from PIL import Image

from video_scribe.cancellation import (
    CancelToken,
    JobCancelledError,
    run_cancellable_subprocess,
)
from video_scribe.export.markdown import (
    _assets_exist,
    _is_valid_mermaid,
    _render_list,
    count_assets,
    format_heading_text,
    output_stem,
    render_markdown,
    should_prepend_title,
    sync_assets,
)
from video_scribe.export.mermaid_render import (
    MermaidRendererFn,
    materialize_mermaid_assets,
)
from video_scribe.export.privacy_export import privacy_view_banner_text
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

# --- Word (OOXML) Markdown-style visual palette -------------------------------
_CODE_FILL = "F6F8FA"
_CODE_BORDER = "D0D7DE"
_CODE_ACCENT = "4F6BED"
_INLINE_CODE_FILL = "EFF2F5"
_CALLOUT_FILL = "F8FAFC"
_CALLOUT_ACCENT = "94A3B8"
_CODE_FONT = "Consolas"
_CJK_FONT = "Microsoft YaHei"

# OOXML schema child orders (Microsoft Word rejects out-of-order children and
# prompts a "corrupted content" repair, so every inserted element is placed by
# these tables rather than blindly appended).
_PPR_ORDER = (
    "pStyle",
    "keepNext",
    "keepLines",
    "pageBreakBefore",
    "framePr",
    "widowControl",
    "numPr",
    "suppressLineNumbers",
    "pBdr",
    "shd",
    "tabs",
    "suppressAutoHyphens",
    "kinsoku",
    "wordWrap",
    "overflowPunct",
    "topLinePunct",
    "autoSpaceDE",
    "autoSpaceDN",
    "bidi",
    "adjustRightInd",
    "snapToGrid",
    "spacing",
    "ind",
    "contextualSpacing",
    "mirrorIndents",
    "suppressOverlap",
    "jc",
    "textDirection",
    "textAlignment",
    "textboxTightWrap",
    "outlineLvl",
    "divId",
    "cnfStyle",
    "rPr",
    "sectPr",
    "pPrChange",
)
_RPR_ORDER = (
    "rStyle",
    "rFonts",
    "b",
    "bCs",
    "i",
    "iCs",
    "caps",
    "smallCaps",
    "strike",
    "dstrike",
    "outline",
    "shadow",
    "emboss",
    "imprint",
    "noProof",
    "snapToGrid",
    "vanish",
    "webHidden",
    "color",
    "spacing",
    "w",
    "kern",
    "position",
    "sz",
    "szCs",
    "highlight",
    "u",
    "effect",
    "bdr",
    "shd",
    "fitText",
    "vertAlign",
    "rtl",
    "cs",
    "em",
    "lang",
    "eastAsianLayout",
    "specVanish",
    "oMath",
    "rPrChange",
)
_PBDR_ORDER = ("top", "left", "bottom", "right", "between", "bar")
_STYLE_ORDER = (
    "name",
    "aliases",
    "basedOn",
    "next",
    "link",
    "autoRedefine",
    "hidden",
    "uiPriority",
    "semiHidden",
    "unhideWhenUsed",
    "qFormat",
    "locked",
    "personal",
    "personalCompose",
    "personalReply",
    "rsid",
    "pPr",
    "rPr",
    "tblPr",
    "trPr",
    "tcPr",
    "tblStylePr",
)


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


@lru_cache(maxsize=4)
def _pandoc_supports_sandbox(executable: str) -> bool:
    try:
        completed = subprocess.run(
            [executable, "--help"],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    help_text = f"{completed.stdout or ''}\n{completed.stderr or ''}"
    return "--sandbox" in help_text


_REMOTE_URI_RE = re.compile(r"^(?:https?|ftp|file|data):", re.IGNORECASE)
_MD_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*(?:<(?P<angle>[^>\r\n]+)>|(?P<url>[^)\s]+))[^)]*\)",
    re.IGNORECASE,
)
_MD_REF_DEF_RE = re.compile(
    r"^[ \t]{0,3}\[[^\]]+\]:[ \t]*"
    r"(?:<(?P<angle>[^>\r\n]+)>|(?P<url>\S+))[^\r\n]*",
    re.MULTILINE,
)
_HTML_RESOURCE_TAG_RE = re.compile(
    r"<(?:img|source|iframe|object|embed|video|audio)\b[^>]*>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_RESOURCE_ATTR_RE = re.compile(
    r"\b(?:src|href|data|poster)\s*=\s*"
    r"(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)'|(?P<bare>[^\s>]+))",
    re.IGNORECASE,
)


def _is_external_resource(url: str | None) -> bool:
    value = (url or "").strip().strip("<>").strip()
    if not value:
        return False
    if value.startswith("//") or value.startswith("\\\\"):
        return True
    return bool(_REMOTE_URI_RE.match(value))


def _strip_external_resources(text: str) -> tuple[str, int]:
    """Replace remote/absolute resource references with a safe plain-text placeholder."""
    blocked = 0
    output: list[str] = []
    buffer: list[str] = []
    in_fence = False
    fence_char = ""
    fence_length = 0

    def _md_repl(match: re.Match[str]) -> str:
        nonlocal blocked
        url = match.group("angle") or match.group("url")
        if _is_external_resource(url):
            blocked += 1
            return "[blocked external resource]"
        return match.group(0)

    def _ref_repl(match: re.Match[str]) -> str:
        nonlocal blocked
        url = match.group("angle") or match.group("url")
        if _is_external_resource(url):
            blocked += 1
            return "[blocked external resource]"
        return match.group(0)

    def _html_repl(match: re.Match[str]) -> str:
        nonlocal blocked
        tag = match.group(0)
        for attr in _HTML_RESOURCE_ATTR_RE.finditer(tag):
            url = attr.group("double") or attr.group("single") or attr.group("bare")
            if _is_external_resource(url):
                blocked += 1
                return "[blocked external resource]"
        return tag

    def _flush() -> None:
        if not buffer:
            return
        chunk = "".join(buffer)
        buffer.clear()
        chunk = _MD_IMAGE_RE.sub(_md_repl, chunk)
        chunk = _MD_REF_DEF_RE.sub(_ref_repl, chunk)
        chunk = _HTML_RESOURCE_TAG_RE.sub(_html_repl, chunk)
        output.append(chunk)

    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if in_fence:
            output.append(line)
            if _fence_closes(stripped, fence_char, fence_length):
                in_fence = False
            continue
        opening = _fence_opening(stripped)
        if opening is not None:
            _flush()
            in_fence = True
            fence_char, fence_length = opening
            output.append(line)
            continue
        buffer.append(line)
    _flush()
    return "".join(output), blocked


def _inject_privacy_banner(text: str, banner: str) -> str:
    callout = f"> [!WARNING]\n> {banner}"
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            insert_at = end + len("\n---\n")
            return text[:insert_at] + "\n" + callout + "\n\n" + text[insert_at:]
    return callout + "\n\n" + text


def _write_pandoc_input(
    document: MergedDocument,
    options: ExportOptions,
    output: Path,
    warnings: list[str],
    *,
    mermaid_png_map: Mapping[int, str] | None = None,
    render_mermaid: bool = False,
    privacy_mode: bool = False,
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
        include_toc=False,
    )
    warnings.extend(markdown_warnings)
    if privacy_mode:
        text, blocked = _strip_external_resources(text)
        if blocked:
            warnings.append(
                f"Privacy Shield blocked {blocked} external resource reference(s)"
            )
    banner = privacy_view_banner_text(document)
    if banner:
        text = _inject_privacy_banner(text, banner)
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
    include_toc: bool = False,
) -> bool:
    """True when a ``.docx``-specific Pandoc input must be generated.

    Reusing a Markdown export that may contain a static Markdown TOC, ``.svg``
    links, or raw Mermaid source would leak duplicate or non-embeddable content
    into Word, so rebuild cleanly from IR whenever ``include_toc`` or Mermaid
    handling requires it.
    """
    if document.privacy_view is not None:
        return True
    if include_toc:
        return True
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
    *,
    include_toc: bool = False,
    cancel_token: CancelToken | None = None,
    privacy_mode: bool = False,
) -> bool:
    if privacy_mode and not _pandoc_supports_sandbox(pandoc):
        warnings.append(
            "Pandoc does not support --sandbox; refusing an unrestricted conversion "
            "in Privacy Shield mode (offline python-docx fallback)"
        )
        return False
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
    if privacy_mode:
        command.append("--sandbox")
    if include_toc:
        command += ["--toc", "--toc-depth=3"]
    if options.docx_reference_path:
        reference = Path(options.docx_reference_path)
        if reference.is_file():
            command += ["--reference-doc", str(reference)]
        else:
            warnings.append(f"Reference doc not found, ignoring: {reference}")
    if cancel_token is None:
        completed = subprocess.run(
            command,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PANDOC_TIMEOUT_SEC,
        )
    else:
        completed = run_cancellable_subprocess(
            cancel_token,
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


def _configure_styles(document: _DocxDocumentType) -> None:
    normal = document.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    try:
        normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    except Exception:  # pragma: no cover - style XML differs across templates
        pass


def _local_tag(element: etree._Element) -> str:
    tag = element.tag
    if isinstance(tag, str) and tag.startswith("{"):
        return tag.rsplit("}", 1)[1]
    return str(tag)


def _insert_ordered(
    parent: etree._Element, child: etree._Element, order: tuple[str, ...]
) -> None:
    """Insert ``child`` so siblings follow the OOXML schema sequence."""
    name = _local_tag(child)
    if name in order:
        position = order.index(name)
        for existing in parent:
            sibling = _local_tag(existing)
            if sibling in order and order.index(sibling) > position:
                existing.addprevious(child)
                return
    parent.append(child)


def _get_or_add_child(
    parent: etree._Element, name: str, order: tuple[str, ...]
) -> etree._Element:
    existing = parent.find(qn(f"w:{name}"))
    if existing is not None:
        return existing
    child = etree.Element(qn(f"w:{name}"))
    _insert_ordered(parent, child, order)
    return child


def _set_w_attr(element: etree._Element, name: str, value: str) -> None:
    element.set(qn(f"w:{name}"), value)


def _apply_border(
    borders: etree._Element,
    side: str,
    *,
    size: int,
    space: int,
    color: str,
) -> None:
    border = _get_or_add_child(borders, side, _PBDR_ORDER)
    _set_w_attr(border, "val", "single")
    _set_w_attr(border, "sz", str(size))
    _set_w_attr(border, "space", str(space))
    _set_w_attr(border, "color", color)


def _apply_code_block_properties(paragraph_properties: etree._Element) -> None:
    """GitHub-style code card: hairline border, indigo left bar, soft fill."""
    borders = _get_or_add_child(paragraph_properties, "pBdr", _PPR_ORDER)
    _apply_border(borders, "top", size=4, space=6, color=_CODE_BORDER)
    _apply_border(borders, "right", size=4, space=6, color=_CODE_BORDER)
    _apply_border(borders, "bottom", size=4, space=6, color=_CODE_BORDER)
    _apply_border(borders, "left", size=18, space=8, color=_CODE_ACCENT)

    shading = _get_or_add_child(paragraph_properties, "shd", _PPR_ORDER)
    _set_w_attr(shading, "val", "clear")
    _set_w_attr(shading, "color", "auto")
    _set_w_attr(shading, "fill", _CODE_FILL)

    spacing = _get_or_add_child(paragraph_properties, "spacing", _PPR_ORDER)
    _set_w_attr(spacing, "before", "120")
    _set_w_attr(spacing, "after", "140")
    _set_w_attr(spacing, "line", "264")
    _set_w_attr(spacing, "lineRule", "auto")

    indent = _get_or_add_child(paragraph_properties, "ind", _PPR_ORDER)
    _set_w_attr(indent, "left", "120")
    _set_w_attr(indent, "right", "120")


def _apply_callout_properties(paragraph_properties: etree._Element) -> None:
    """Blockquote/callout box: cool grey fill with a slate left accent bar."""
    borders = _get_or_add_child(paragraph_properties, "pBdr", _PPR_ORDER)
    _apply_border(borders, "left", size=18, space=8, color=_CALLOUT_ACCENT)

    shading = _get_or_add_child(paragraph_properties, "shd", _PPR_ORDER)
    _set_w_attr(shading, "val", "clear")
    _set_w_attr(shading, "color", "auto")
    _set_w_attr(shading, "fill", _CALLOUT_FILL)

    spacing = _get_or_add_child(paragraph_properties, "spacing", _PPR_ORDER)
    _set_w_attr(spacing, "before", "100")
    _set_w_attr(spacing, "after", "120")

    indent = _get_or_add_child(paragraph_properties, "ind", _PPR_ORDER)
    _set_w_attr(indent, "left", "240")
    _set_w_attr(indent, "right", "120")


def _apply_verbatim_font(
    run_properties: etree._Element, *, half_points: int
) -> None:
    """Consolas + Microsoft YaHei at a fixed size, never touching ``w:color``."""
    fonts = _get_or_add_child(run_properties, "rFonts", _RPR_ORDER)
    for attribute in ("ascii", "hAnsi", "cs"):
        _set_w_attr(fonts, attribute, _CODE_FONT)
    _set_w_attr(fonts, "eastAsia", _CJK_FONT)
    _set_w_attr(_get_or_add_child(run_properties, "sz", _RPR_ORDER), "val", str(half_points))
    _set_w_attr(
        _get_or_add_child(run_properties, "szCs", _RPR_ORDER), "val", str(half_points)
    )


def _style_markdown_styles(styles_root: etree._Element) -> None:
    for style in styles_root.iter(qn("w:style")):
        style_id = style.get(qn("w:styleId"))
        if style_id == "SourceCode":
            paragraph_properties = _get_or_add_child(style, "pPr", _STYLE_ORDER)
            for word_wrap in paragraph_properties.findall(qn("w:wordWrap")):
                paragraph_properties.remove(word_wrap)
            _apply_code_block_properties(paragraph_properties)
            _apply_verbatim_font(
                _get_or_add_child(style, "rPr", _STYLE_ORDER), half_points=19
            )
        elif style_id == "VerbatimChar":
            # No ``w:shd`` here: token styles (KeywordTok/...) are based on this
            # character style and would double-shade SourceCode runs.
            _apply_verbatim_font(
                _get_or_add_child(style, "rPr", _STYLE_ORDER), half_points=20
            )
        elif style_id == "BlockText":
            _apply_callout_properties(_get_or_add_child(style, "pPr", _STYLE_ORDER))


def _shade_inline_code_runs(document_root: etree._Element) -> None:
    for paragraph in document_root.iter(qn("w:p")):
        paragraph_properties = paragraph.find(qn("w:pPr"))
        paragraph_style = None
        if paragraph_properties is not None:
            p_style = paragraph_properties.find(qn("w:pStyle"))
            if p_style is not None:
                paragraph_style = p_style.get(qn("w:val"))
        if paragraph_style == "SourceCode":
            continue
        for run in paragraph.iter(qn("w:r")):
            run_properties = run.find(qn("w:rPr"))
            if run_properties is None:
                continue
            run_style = run_properties.find(qn("w:rStyle"))
            if run_style is None or run_style.get(qn("w:val")) != "VerbatimChar":
                continue
            if run_properties.find(qn("w:shd")) is not None:
                continue
            shading = etree.Element(qn("w:shd"))
            _set_w_attr(shading, "val", "clear")
            _set_w_attr(shading, "color", "auto")
            _set_w_attr(shading, "fill", _INLINE_CODE_FILL)
            _insert_ordered(run_properties, shading, _RPR_ORDER)


def _parse_ooxml_part(raw: bytes) -> etree._Element:
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, remove_blank_text=False
    )
    return etree.fromstring(raw, parser)


def _serialize_ooxml_part(original: bytes, root: etree._Element) -> bytes:
    declaration = b""
    if original.lstrip().startswith(b"<?xml"):
        end = original.find(b"?>")
        if end != -1:
            declaration = original[: end + 2] + b"\n"
    return declaration + etree.tostring(root, encoding="UTF-8", xml_declaration=False)


def _replace_file_with_retry(source: Path, target: Path, attempts: int = 3) -> None:
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.15)


def _rewrite_docx_zip(docx_path: Path, replacements: Mapping[str, bytes]) -> None:
    """Rewrite only the changed parts, copying every other entry byte-for-byte."""
    temporary = docx_path.with_name(f".{docx_path.name}.{uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(docx_path) as source:
            with zipfile.ZipFile(temporary, "w") as destination:
                for info in source.infolist():
                    data = replacements.get(info.filename)
                    if data is None:
                        data = source.read(info.filename)
                    clone = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                    clone.compress_type = info.compress_type
                    clone.external_attr = info.external_attr
                    clone.internal_attr = info.internal_attr
                    clone.create_system = info.create_system
                    clone.comment = info.comment
                    destination.writestr(clone, data)
        _replace_file_with_retry(temporary, docx_path)
    finally:
        temporary.unlink(missing_ok=True)


def _apply_markdown_docx_styles(docx_path: Path) -> None:
    """Give a Pandoc-produced ``.docx`` GitHub-style code cards and callouts.

    Only ``word/styles.xml`` and ``word/document.xml`` are rewritten; every
    other ZIP part (footnotes, media, rels, ``[Content_Types].xml``) is copied
    verbatim so native equations, images and footnotes survive untouched.
    """
    path = Path(docx_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    with zipfile.ZipFile(path) as archive:
        try:
            styles_raw = archive.read("word/styles.xml")
            document_raw = archive.read("word/document.xml")
        except KeyError as exc:
            raise ValueError(f"missing OOXML part: {exc}") from exc

    styles_root = _parse_ooxml_part(styles_raw)
    document_root = _parse_ooxml_part(document_raw)
    _style_markdown_styles(styles_root)
    _shade_inline_code_runs(document_root)

    _rewrite_docx_zip(
        path,
        {
            "word/styles.xml": _serialize_ooxml_part(styles_raw, styles_root),
            "word/document.xml": _serialize_ooxml_part(document_raw, document_root),
        },
    )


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


def _add_code(document: _DocxDocumentType, block: DocumentBlock) -> None:
    paragraph = document.add_paragraph(style="No Spacing")
    _apply_code_block_properties(paragraph._p.get_or_add_pPr())
    run = paragraph.add_run()
    run.font.name = _CODE_FONT
    run.font.size = Pt(9.5)
    run_properties = run._element.get_or_add_rPr()
    fonts = run_properties.find(qn("w:rFonts"))
    if fonts is None:  # pragma: no cover - ``font.name`` always creates rFonts
        fonts = _get_or_add_child(run_properties, "rFonts", _RPR_ORDER)
    _set_w_attr(fonts, "cs", _CODE_FONT)
    _set_w_attr(fonts, "eastAsia", _CJK_FONT)
    _set_w_attr(_get_or_add_child(run_properties, "szCs", _RPR_ORDER), "val", "19")
    lines = block.text.rstrip("\n").split("\n")
    for index, line in enumerate(lines):
        if index:
            run.add_break()
        run.add_text(line)


def _add_table(
    document: _DocxDocumentType,
    block: DocumentBlock,
    *,
    privacy_mode: bool = False,
) -> int:
    blocked_total = 0

    def _clean(value: str) -> str:
        nonlocal blocked_total
        if not privacy_mode or not value:
            return value
        cleaned, blocked = _strip_external_resources(value)
        blocked_total += blocked
        return cleaned

    rows = [list(row) for row in block.table_rows]
    width = max([len(block.table_headers), *(len(row) for row in rows)], default=0)
    if width == 0:
        document.add_paragraph(_clean(block.text))
        return blocked_total
    headers = list(block.table_headers) + [""] * (width - len(block.table_headers))
    table = document.add_table(rows=1, cols=width)
    try:
        table.style = "Table Grid"
    except KeyError:  # pragma: no cover - minimal document template
        pass
    for column, header in enumerate(headers):
        cell = table.rows[0].cells[column]
        cell.text = _clean(header)
        if cell.paragraphs and cell.paragraphs[0].runs:
            cell.paragraphs[0].runs[0].font.bold = True
    for row in rows:
        padded = row + [""] * (width - len(row))
        cells = table.add_row().cells
        for column, value in enumerate(padded[:width]):
            cells[column].text = _clean(value)
    return blocked_total


def _add_figure(
    document: _DocxDocumentType,
    block: DocumentBlock,
    options: ExportOptions,
    output: Path,
    source_assets_dir: Path | None,
    warnings: list[str],
    *,
    mermaid_png: str | None = None,
    render_mermaid: bool = False,
    privacy_mode: bool = False,
) -> int:
    blocked_caption = 0
    image_path = _resolve_figure_path(block, output, source_assets_dir)
    valid_mermaid = _is_valid_mermaid(block.mermaid_code)
    caption = " ".join(block.text.split())
    if privacy_mode and caption:
        caption, blocked_caption = _strip_external_resources(caption)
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
    return blocked_caption


def _add_small_note(document: _DocxDocumentType, text: str) -> None:
    paragraph = document.add_paragraph()
    run = paragraph.add_run(text)
    run.italic = True
    run.font.size = Pt(8)
    run.font.color.rgb = RGBColor(0x66, 0x66, 0x66)


def _add_python_docx_toc(
    document: _DocxDocumentType,
    document_ir: MergedDocument,
    *,
    skip_opening_h1_index: int | None,
    privacy_mode: bool = False,
) -> None:
    entries: list[tuple[int, str]] = []
    for idx, block in enumerate(document_ir.blocks):
        if block.block_type != BlockType.HEADING:
            continue
        if skip_opening_h1_index is not None and idx == skip_opening_h1_index:
            continue
        level = max(1, min(6, block.heading_level or 2))
        if level > 4:
            continue
        label = format_heading_text(block).strip()
        if privacy_mode and label:
            label, _ = _strip_external_resources(label)
        if label:
            entries.append((level, label))
    if not entries:
        return
    use_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in document_ir.title) or any(
        "\u4e00" <= ch <= "\u9fff" for _, lbl in entries for ch in lbl
    )
    document.add_heading("目录" if use_cjk else "Table of Contents", level=2)
    min_level = min(lvl for lvl, _ in entries)
    for level, label in entries:
        p = document.add_paragraph()
        p.paragraph_format.left_indent = Inches(0.22 * max(0, level - min_level))
        run = p.add_run(f"• {label}")
        run.font.size = Pt(10)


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
    include_toc: bool = False,
    privacy_mode: bool = False,
) -> None:
    blocked_resources = 0

    def _sanitize_text(value: str) -> str:
        nonlocal blocked_resources
        if not privacy_mode or not value:
            return value
        cleaned, blocked = _strip_external_resources(value)
        blocked_resources += blocked
        return cleaned

    document = DocxDocument()
    _configure_styles(document)

    title = _sanitize_text(" ".join(document_ir.title.split()))
    prepended_title = should_prepend_title(document_ir)
    if prepended_title:
        document.add_heading(title, level=1)

    banner = privacy_view_banner_text(document_ir)
    if banner:
        banner_paragraph = document.add_paragraph()
        banner_run = banner_paragraph.add_run(banner)
        banner_run.bold = True
        banner_run.font.color.rgb = RGBColor(0xB0, 0x00, 0x20)
    if document_ir.privacy_view is not None:
        document.core_properties.title = title
        document.core_properties.comments = ""
        document.core_properties.subject = ""

    opening_h1_index: int | None = None
    if (
        not prepended_title
        and document_ir.blocks
        and document_ir.blocks[0].block_type == BlockType.HEADING
        and (document_ir.blocks[0].heading_level or 2) == 1
    ):
        opening_h1_index = 0

    toc_inserted = False
    if include_toc and (prepended_title or opening_h1_index is None):
        _add_python_docx_toc(
            document,
            document_ir,
            skip_opening_h1_index=opening_h1_index,
            privacy_mode=privacy_mode,
        )
        toc_inserted = True

    png_map = mermaid_png_map or {}
    footnote_index = 0
    for block_index, block in enumerate(document_ir.blocks):
        if block.block_type == BlockType.HEADING:
            level = max(1, min(6, block.heading_level or 2))
            heading_line = _sanitize_text(format_heading_text(block))
            if heading_line:
                document.add_heading(heading_line, level=level)
            if include_toc and not toc_inserted and block_index == opening_h1_index:
                _add_python_docx_toc(
                    document,
                    document_ir,
                    skip_opening_h1_index=opening_h1_index,
                    privacy_mode=privacy_mode,
                )
                toc_inserted = True
        elif block.block_type == BlockType.PARAGRAPH:
            document.add_paragraph(_sanitize_text(block.text.strip()))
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
                    _sanitize_text(body),
                    style="List Number" if numeric else "List Bullet",
                )
        elif block.block_type == BlockType.TABLE:
            blocked_resources += _add_table(
                document, block, privacy_mode=privacy_mode
            )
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
            blocked_resources += _add_figure(
                document,
                block,
                options,
                output,
                source_assets_dir,
                warnings,
                mermaid_png=png_map.get(block_index),
                render_mermaid=render_mermaid,
                privacy_mode=privacy_mode,
            )
        elif block.block_type == BlockType.CALLOUT:
            paragraph = document.add_paragraph()
            _apply_callout_properties(paragraph._p.get_or_add_pPr())
            run = paragraph.add_run(f"Note: {_sanitize_text(block.text.strip())}")
            run.italic = True
        elif block.block_type == BlockType.FOOTNOTE:
            footnote_index += 1
            paragraph = document.add_paragraph()
            run = paragraph.add_run(f"{footnote_index}. {_sanitize_text(block.text.strip())}")
            run.font.size = Pt(8)

        if block.redaction_uncertain:
            _add_small_note(
                document,
                "[redaction_uncertain] Portions of this block overlap a masked "
                "region; verify against the local original.",
            )
        if options.include_timestamps and block.provenance is not None:
            _add_small_note(
                document,
                f"t={block.provenance.timestamp_start:.2f}s "
                f"frames={','.join(block.provenance.frame_ids[:3])}",
            )

    if blocked_resources:
        warnings.append(
            f"Privacy Shield blocked {blocked_resources} external resource reference(s)"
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
    include_toc: bool = False,
    privacy_mode: bool | None = None,
    cancel_token: CancelToken | None = None,
) -> ExportArtifact:
    """Export Word, preferring Pandoc when available and falling back to python-docx."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    effective_privacy_mode = (
        doc.privacy_view is not None if privacy_mode is None else bool(privacy_mode)
    )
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
            cancel_token=cancel_token,
        )

    target = output / f"{output_stem(doc)}.docx"
    pandoc = _pandoc_executable()
    dedicated_input = _needs_dedicated_pandoc_input(
        doc,
        options,
        effective_export_svg=effective_export_svg,
        effective_render_mermaid=effective_render_mermaid,
        mermaid_png_map=png_map,
        include_toc=include_toc,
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
                if effective_privacy_mode:
                    raw_markdown, blocked_count = _strip_external_resources(raw_markdown)
                    if blocked_count:
                        warnings.append(
                            f"Privacy Shield blocked {blocked_count} external resource reference(s)"
                        )
                banner = privacy_view_banner_text(doc)
                if banner and banner not in raw_markdown:
                    raw_markdown = _inject_privacy_banner(raw_markdown, banner)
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
                    privacy_mode=effective_privacy_mode,
                )
                temporary_input = pandoc_input
            pandoc_kwargs: dict[str, Any] = {}
            if include_toc:
                pandoc_kwargs["include_toc"] = True
            if cancel_token is not None:
                pandoc_kwargs["cancel_token"] = cancel_token
            if effective_privacy_mode:
                pandoc_kwargs["privacy_mode"] = True
            pandoc_ok = _run_pandoc(
                pandoc, pandoc_input, target, output, options, warnings,
                **pandoc_kwargs,
            )
            if pandoc_ok:
                custom_reference = bool(options.docx_reference_path) and Path(
                    str(options.docx_reference_path)
                ).is_file()
                if not custom_reference:
                    try:
                        _apply_markdown_docx_styles(target)
                    except Exception as exc:
                        warnings.append(
                            "Markdown docx styling skipped "
                            f"({exc.__class__.__name__}): {exc}"
                        )
                return ExportArtifact(
                    format=ExportFormat.DOCX,
                    path=str(target),
                    size_bytes=target.stat().st_size,
                    engine="pandoc",
                    assets_count=count_assets(output),
                    warnings=warnings,
                )
        except JobCancelledError:
            raise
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
        include_toc=include_toc,
        privacy_mode=effective_privacy_mode,
    )
    return ExportArtifact(
        format=ExportFormat.DOCX,
        path=str(target),
        size_bytes=target.stat().st_size,
        engine="python-docx",
        assets_count=count_assets(output),
        warnings=warnings,
    )
