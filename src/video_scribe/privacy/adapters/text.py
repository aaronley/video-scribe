"""Secure plain-text / Markdown inspection and whitelist projection (Track 3B)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from video_scribe.cancellation import CancelToken
from video_scribe.privacy.adapters.base import (
    InspectionContext,
    detect_and_absorb_text,
    make_block,
)
from video_scribe.privacy.models import DocumentAdapterResult
from video_scribe.privacy.semantic_engines import CompositeSemanticDetector
from video_scribe.schemas.document_ir import BlockType
from video_scribe.schemas.privacy import MarkCategory, ReasonCode

__all__ = ["inspect_text"]

_DETECTOR_ID = "privacy.documents.text"
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_UNCLOSED_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*\Z")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_SETEXT_RE = re.compile(r"^\s*(=+|-{2,})\s*$")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")
_TABLE_SEPARATOR_RE = re.compile(
    r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$"
)
_REMOTE_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*<?(https?://[^\s)>]+)", re.IGNORECASE
)
_REMOTE_LINK_RE = re.compile(
    r"(?<!!)\[[^\]]*\]\(\s*<?(https?://[^\s)>]+)", re.IGNORECASE
)
_REFERENCE_DEFINITION_RE = re.compile(
    r"^\s{0,3}\[[^\]]+\]:\s*<?(https?://\S+)", re.IGNORECASE | re.MULTILINE
)
_REFERENCE_DEFINITION_LINE_RE = re.compile(
    r"^\s{0,3}\[[^\]]+\]:\s*\S+", re.IGNORECASE
)
_HTML_IMAGE_RE = re.compile(
    r"<img\b[^>]*\bsrc\s*=\s*[\"']?(https?://[^\"'\s>]+)", re.IGNORECASE
)
_HTML_LINK_RE = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*[\"']?(https?://[^\"'\s>]+)", re.IGNORECASE
)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_INLINE_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_REFERENCE_LINK_RE = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_INVISIBLE_CONTROL_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)


def _unsupported(context: InspectionContext, message: str) -> DocumentAdapterResult:
    context.add_finding(
        MarkCategory.UNKNOWN_MARK,
        detector_id=_DETECTOR_ID,
        reason=ReasonCode.UNSUPPORTED_FORMAT,
        confidence=1.0,
    )
    return context.finalize(
        "text",
        (),
        force_block=True,
        extra_reason=ReasonCode.UNSUPPORTED_FORMAT,
    )


def _strip_frontmatter(text: str) -> tuple[str, int]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return text, 0
    for index in range(1, len(lines)):
        if lines[index].strip() in {"---", "..."}:
            keys = 0
            for line in lines[1:index]:
                if ":" in line and not line.lstrip().startswith("#"):
                    keys += 1
            return "".join(lines[index + 1 :]), keys
    return text, 0


def _detect_remote_references(context: InspectionContext, text: str) -> None:
    matches = (
        ("markdown_remote_image", _REMOTE_IMAGE_RE),
        ("markdown_remote_link", _REMOTE_LINK_RE),
        ("markdown_reference_url", _REFERENCE_DEFINITION_RE),
        ("html_remote_image", _HTML_IMAGE_RE),
        ("html_remote_link", _HTML_LINK_RE),
    )
    for hidden_type, pattern in matches:
        count = len(pattern.findall(text))
        if not count:
            continue
        context.add_finding(
            MarkCategory.CODE_ID,
            detector_id=_DETECTOR_ID,
            hidden_type=hidden_type,
        )
        context.metadata_summary[f"text_{hidden_type}_count"] = str(count)


def _sanitize_inline(text: str) -> str:
    text = _INLINE_IMAGE_RE.sub("", text)
    text = _INLINE_LINK_RE.sub(r"\1", text)
    text = _REFERENCE_LINK_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub("", text)
    return text.strip()


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _consume_code_fence(lines: list[str], index: int) -> tuple[str, str | None, int]:
    stripped = lines[index].strip()
    fence = stripped[:3]
    language = stripped[3:].strip() or None
    code_lines: list[str] = []
    index += 1
    while index < len(lines) and not lines[index].strip().startswith(fence):
        code_lines.append(lines[index])
        index += 1
    return "\n".join(code_lines), language, index + 1


def _consume_equation_block(lines: list[str], index: int) -> tuple[str, int]:
    stripped = lines[index].strip()
    equation_lines: list[str] = []
    opener = "$$" if stripped.startswith("$$") else r"\["
    closer = "$$" if opener == "$$" else r"\]"
    current = stripped[len(opener) :] if stripped != opener else ""
    if current.endswith(closer) and current:
        return current[: -len(closer)].strip(), index + 1
    if current:
        equation_lines.append(current)
    index += 1
    while index < len(lines) and not lines[index].strip().endswith(closer):
        equation_lines.append(lines[index])
        index += 1
    if index < len(lines):
        tail = lines[index].strip()
        if tail != closer:
            equation_lines.append(tail[: -len(closer)].rstrip())
        index += 1
    return "\n".join(equation_lines).strip(), index


def _project_markdown(context: InspectionContext, text: str) -> list[Any]:
    lines = text.splitlines()
    blocks: list[Any] = []
    index = 0
    paragraph_lines: list[str] = []

    def next_block_id() -> str:
        return f"{context.source_id}_b{len(blocks):04d}"

    def flush_paragraph() -> None:
        nonlocal paragraph_lines
        joined = " ".join(part for part in paragraph_lines if part.strip()).strip()
        paragraph_lines = []
        if joined:
            blocks.append(
                make_block(
                    block_id=next_block_id(),
                    block_type=BlockType.PARAGRAPH,
                    text=joined,
                )
            )

    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            flush_paragraph()
            index += 1
            continue

        if _REFERENCE_DEFINITION_LINE_RE.match(line):
            flush_paragraph()
            index += 1
            continue

        if stripped.startswith("```") or stripped.startswith("~~~"):
            flush_paragraph()
            code_text, language, index = _consume_code_fence(lines, index)
            blocks.append(
                make_block(
                    block_id=next_block_id(),
                    block_type=BlockType.CODE,
                    text=code_text,
                    code_language=language,
                )
            )
            continue

        if stripped.startswith("$$") or stripped.startswith(r"\["):
            flush_paragraph()
            eq_text, index = _consume_equation_block(lines, index)
            blocks.append(
                make_block(
                    block_id=next_block_id(),
                    block_type=BlockType.EQUATION,
                    text=eq_text,
                )
            )
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            flush_paragraph()
            blocks.append(
                make_block(
                    block_id=next_block_id(),
                    block_type=BlockType.HEADING,
                    text=_sanitize_inline(heading.group(2)),
                    heading_level=len(heading.group(1)),
                )
            )
            index += 1
            continue

        if index + 1 < len(lines) and _SETEXT_RE.match(lines[index + 1]):
            flush_paragraph()
            level = 1 if lines[index + 1].strip().startswith("=") else 2
            blocks.append(
                make_block(
                    block_id=next_block_id(),
                    block_type=BlockType.HEADING,
                    text=_sanitize_inline(stripped),
                    heading_level=level,
                )
            )
            index += 2
            continue

        if (
            "|" in line
            and index + 1 < len(lines)
            and _TABLE_SEPARATOR_RE.match(lines[index + 1])
        ):
            flush_paragraph()
            headers = _split_table_row(line)
            index += 2
            rows: list[list[str]] = []
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                rows.append(_split_table_row(lines[index]))
                index += 1
            blocks.append(
                make_block(
                    block_id=next_block_id(),
                    block_type=BlockType.TABLE,
                    text="\n".join(
                        "\t".join(row) for row in [headers, *rows]
                    ),
                    table_headers=headers,
                    table_rows=rows,
                )
            )
            continue

        if _LIST_RE.match(line):
            flush_paragraph()
            blocks.append(
                make_block(
                    block_id=next_block_id(),
                    block_type=BlockType.LIST,
                    text=_sanitize_inline(stripped),
                )
            )
            index += 1
            continue

        paragraph_lines.append(_sanitize_inline(stripped))
        index += 1
    flush_paragraph()
    return blocks


def inspect_text(
    path: Path,
    *,
    context: InspectionContext,
    cancel_token: CancelToken | None = None,
) -> DocumentAdapterResult:
    """Inspect a text/Markdown source and project only visible content."""
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    try:
        data = path.read_bytes()
    except OSError:
        return _unsupported(context, "text document cannot be read")
    if data.startswith(b"%PDF-") or data.startswith(b"PK\x03\x04") or data.startswith(
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    ):
        return _unsupported(context, "binary document renamed as text")
    if b"\x00" in data:
        return _unsupported(context, "text document contains NUL bytes")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _unsupported(context, "text document is not valid UTF-8")

    invisible_count = len(_INVISIBLE_CONTROL_RE.findall(text))
    if invisible_count:
        context.add_finding(
            MarkCategory.HIDDEN_CONTENT,
            detector_id=_DETECTOR_ID,
            hidden_type="text_invisible_control_chars",
        )
        context.metadata_summary["text_invisible_control_count"] = str(
            invisible_count
        )
        text = _INVISIBLE_CONTROL_RE.sub("", text)

    text_without_frontmatter, frontmatter_keys = _strip_frontmatter(text)
    if text_without_frontmatter is not text:
        context.add_finding(
            MarkCategory.DOC_METADATA,
            detector_id=_DETECTOR_ID,
            hidden_type="yaml_frontmatter",
        )
        context.metadata_summary["text_frontmatter_key_count"] = str(frontmatter_keys)

    comments = _HTML_COMMENT_RE.findall(text_without_frontmatter)
    if comments:
        context.add_finding(
            MarkCategory.HIDDEN_CONTENT,
            detector_id=_DETECTOR_ID,
            hidden_type="html_comment",
        )
        context.metadata_summary["text_html_comment_count"] = str(len(comments))
    closed_removed = _HTML_COMMENT_RE.sub("", text_without_frontmatter)
    if _UNCLOSED_HTML_COMMENT_RE.search(closed_removed):
        context.add_finding(
            MarkCategory.HIDDEN_CONTENT,
            detector_id=_DETECTOR_ID,
            hidden_type="html_comment_unclosed",
        )
        context.metadata_summary["text_html_comment_unclosed"] = "1"
    visible_source = _UNCLOSED_HTML_COMMENT_RE.sub("", closed_removed)
    _detect_remote_references(context, visible_source)

    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    blocks = _project_markdown(context, visible_source)
    detector = CompositeSemanticDetector()
    for block in blocks:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        detect_and_absorb_text(
            context,
            detector,
            str(block.text),
            source=context.source(0),
        )
    return context.finalize("text", blocks)
