"""MIT/BSD PDF security inspection and whitelist projection (Track 3B)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from video_scribe.cancellation import CancelToken
from video_scribe.privacy.adapters.base import (
    MAX_PDF_PAGES,
    InspectionContext,
    detect_and_absorb_text,
    detector_unavailable_result,
)
from video_scribe.privacy.models import DocumentAdapterResult
from video_scribe.privacy.semantic_engines import CompositeSemanticDetector
from video_scribe.schemas.document_ir import BlockType
from video_scribe.schemas.privacy import MarkCategory, ReasonCode

__all__ = ["inspect_pdf"]

_DETECTOR_ID = "privacy.documents.pdf"
_PROTECTED_MARKERS = (
    (b"/JavaScript", "javascript"),
    (b"/JS", "javascript"),
    (b"/OpenAction", "open_action"),
    (b"/Launch", "launch_action"),
    (b"/GoToR", "remote_action"),
    (b"/SubmitForm", "submit_form"),
)
_HIDDEN_MARKERS = (
    (b"/OCProperties", "optional_content"),
    (b"/OCGs", "optional_content"),
    (b"/AcroForm", "acroform"),
    (b"/Fields", "acroform_fields"),
    (b"/XFA", "xfa"),
    (b"/EmbeddedFiles", "embedded_files"),
    (b"/Filespec", "embedded_file_spec"),
    (b"/FileAttachment", "file_attachment"),
    (b"/RichMedia", "rich_media"),
    (b"/3D", "3d_annotation"),
)
_METADATA_MARKERS = (b"<x:xmpmeta", b"<rdf:RDF", b"/Metadata")
_ANNOT_HIDDEN_SUBTYPES = frozenset({"/FileAttachment", "/RichMedia", "/3D"})
_ANNOT_TEXT_SUBTYPES = frozenset({"/Text", "/FreeText", "/Popup"})
_SENSITIVE_OUTLINE_RE = re.compile(
    r"(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|\b(?:confidential|internal only|do not distribute|trade secret)\b)",
    re.IGNORECASE,
)
_INVISIBLE_RENDER_RE = re.compile(rb"/Tr\s*3\b")
_ANNOT_TEXT_RAW_RE = re.compile(rb"/Subtype\s*/(?:Text|FreeText|Popup)")
_ANNOT_LINK_RAW_RE = re.compile(rb"/Subtype\s*/Link")
_OUTLINE_TITLE_RAW_RE = re.compile(rb"/Title\s*\(([^)]{1,200})\)")
_ANNOT_ACTIONS = frozenset(
    {"/JavaScript", "/JS", "/Launch", "/GoToR", "/SubmitForm"}
)


def _missing_dependency(context: InspectionContext, dependency: str) -> DocumentAdapterResult:
    return detector_unavailable_result(
        "pdf",
        dependency,
        job_id=context.job_id,
        source_id=context.source_id,
        policy_engine=context.policy_engine,
        source_classification=context.source_classification,
    )


def _resolve(value: Any) -> Any:
    try:
        return value.get_object() if hasattr(value, "get_object") else value
    except Exception:
        return value


def _add_hidden(
    context: InspectionContext,
    hidden_type: str,
    *,
    category: MarkCategory = MarkCategory.HIDDEN_CONTENT,
    reason: ReasonCode | None = None,
) -> None:
    context.add_finding(
        category,
        detector_id=_DETECTOR_ID,
        reason=reason,
        hidden_type=hidden_type,
    )


def _is_near_white(color: Any) -> bool:
    if color is None:
        return False
    if isinstance(color, (int, float)):
        return float(color) >= 0.97
    if isinstance(color, str):
        return color.casefold() in {"white", "transparent"}
    if isinstance(color, (tuple, list)):
        try:
            values = [float(value) for value in color]
        except (TypeError, ValueError):
            return False
        if len(values) == 1:
            return values[0] >= 0.97
        if len(values) == 3:
            return all(value >= 0.97 for value in values)
        if len(values) == 4:
            return all(value <= 0.03 for value in values)
    return False


def _has_zero_alpha(char: dict[str, Any]) -> bool:
    for key in ("ca", "CA", "alpha", "opacity"):
        value = char.get(key)
        if isinstance(value, (int, float)) and float(value) == 0.0:
            return True
    return False


def _outside_page(char: dict[str, Any], page: Any) -> bool:
    box = getattr(page, "cropbox", None) or getattr(page, "mediabox", None) or page.bbox
    try:
        x0 = float(char.get("x0", 0.0))
        x1 = float(char.get("x1", x0))
        top = float(char.get("top", 0.0))
        bottom = float(char.get("bottom", top))
        return (
            x0 < float(box[0]) - 0.5
            or x1 > float(box[2]) + 0.5
            or top < float(box[1]) - 0.5
            or bottom > float(box[3]) + 0.5
        )
    except (TypeError, ValueError, IndexError):
        return False


def _is_hidden_char(char: dict[str, Any], page: Any) -> bool:
    render_mode = char.get("rendering_mode")
    if render_mode is None:
        render_mode = char.get("render_mode")
    if render_mode == 3:
        return True
    try:
        if float(char.get("size", 0.0)) < 1.0:
            return True
    except (TypeError, ValueError):
        pass
    if _has_zero_alpha(char):
        return True
    color_space = char.get("ncs")
    if isinstance(color_space, str) and color_space.casefold() in {"none", "transparent"}:
        return True
    if _is_near_white(char.get("non_stroking_color")):
        return True
    if _is_near_white(char.get("stroking_color")):
        return True
    return _outside_page(char, page)


def _line_text(chars: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    previous: dict[str, Any] | None = None
    for char in chars:
        text = str(char.get("text", ""))
        if previous is not None and text.strip():
            try:
                gap = float(char.get("x0", 0.0)) - float(previous.get("x1", 0.0))
                size = max(
                    float(previous.get("size", 10.0) or 10.0),
                    float(char.get("size", 10.0) or 10.0),
                )
            except (TypeError, ValueError):
                gap, size = 0.0, 10.0
            if gap > max(1.0, size * 0.22) and parts and not parts[-1].endswith(" "):
                parts.append(" ")
        parts.append(text)
        previous = char
    return "".join(parts)


def _line_size(chars: list[dict[str, Any]]) -> float:
    sizes: list[float] = []
    for char in chars:
        try:
            sizes.append(float(char.get("size", 0.0)))
        except (TypeError, ValueError):
            continue
    if not sizes:
        return 0.0
    sizes.sort()
    return sizes[len(sizes) // 2]


def _group_lines(chars: list[dict[str, Any]]) -> list[tuple[float, list[dict[str, Any]]]]:
    ordered = sorted(
        (char for char in chars if str(char.get("text", "")).strip()),
        key=lambda char: (float(char.get("top", 0.0)), float(char.get("x0", 0.0))),
    )
    lines: list[tuple[float, list[dict[str, Any]]]] = []
    for char in ordered:
        top = float(char.get("top", 0.0))
        size = float(char.get("size", 10.0) or 10.0)
        tolerance = max(1.5, size * 0.35)
        if not lines or abs(top - lines[-1][0]) > tolerance:
            lines.append((top, [char]))
        else:
            lines[-1][1].append(char)
    for _top, line_chars in lines:
        line_chars.sort(key=lambda char: float(char.get("x0", 0.0)))
    return lines


def _project_page(
    context: InspectionContext,
    page: Any,
    *,
    page_index: int,
) -> list[Any]:
    from video_scribe.privacy.adapters.base import make_block

    try:
        visible_page = page.filter(
            lambda obj: obj.get("object_type") != "char"
            or not _is_hidden_char(obj, page)
        )
    except Exception:
        visible_page = page
    hidden_count = 0
    if visible_page is not page:
        hidden_count = max(0, len(page.chars) - len(visible_page.chars))
    if hidden_count:
        context.add_finding(
            MarkCategory.HIDDEN_CONTENT,
            detector_id=_DETECTOR_ID,
            page_index=page_index,
            hidden_type="pdf_hidden_text",
        )
        context.metadata_summary[f"hidden_chars_page_{page_index}"] = str(hidden_count)

    blocks: list[Any] = []
    chars = list(getattr(visible_page, "chars", ()) or ())
    lines = _group_lines(chars)
    sizes = [_line_size(line_chars) for _top, line_chars in lines]
    body_size = 0.0
    if sizes:
        sorted_sizes = sorted(size for size in sizes if size > 0.0)
        if sorted_sizes:
            body_size = sorted_sizes[0]
    paragraph_lines: list[str] = []
    paragraph_index = 0

    def flush_paragraph() -> None:
        nonlocal paragraph_index
        text = "\n".join(part for part in paragraph_lines if part.strip()).strip()
        paragraph_lines.clear()
        if not text:
            return
        blocks.append(
            make_block(
                block_id=f"{context.source_id}_p{page_index:03d}_{paragraph_index:03d}",
                block_type=BlockType.PARAGRAPH,
                text=text,
            )
        )
        paragraph_index += 1

    for line_index, (_top, line_chars) in enumerate(lines):
        text = _line_text(line_chars).strip()
        if not text:
            continue
        size = sizes[line_index]
        is_heading = (
            body_size > 0.0
            and size >= body_size * 1.2
            and len(text) <= 160
            and not text.endswith((".", ";", ","))
        )
        if is_heading:
            flush_paragraph()
            blocks.append(
                make_block(
                    block_id=f"{context.source_id}_p{page_index:03d}_{paragraph_index:03d}",
                    block_type=BlockType.HEADING,
                    text=text,
                    heading_level=1,
                )
            )
            paragraph_index += 1
            continue
        paragraph_lines.append(text)
    flush_paragraph()

    try:
        tables = visible_page.extract_tables()
    except Exception:
        tables = []
    for table_index, table in enumerate(tables):
        if not table:
            continue
        rows = [
            ["" if cell is None else str(cell).strip() for cell in row]
            for row in table
            if row
        ]
        if not rows:
            continue
        blocks.append(
            make_block(
                block_id=f"{context.source_id}_t{page_index:03d}_{table_index:03d}",
                block_type=BlockType.TABLE,
                text="\n".join("\t".join(row) for row in rows),
                table_headers=rows[0],
                table_rows=rows[1:],
            )
        )
    return blocks


def _action_flags(action: Any) -> tuple[bool, bool]:
    if not hasattr(action, "get"):
        return False, False
    try:
        action_obj = action.get_object() if hasattr(action, "get_object") else action
    except Exception:
        action_obj = action
    if not hasattr(action_obj, "get"):
        return False, False
    has_uri = "/URI" in action_obj
    protected = str(action_obj.get("/S", "")) in _ANNOT_ACTIONS
    return has_uri, protected


def _walk_outline_actions(
    node: Any,
    *,
    on_uri: Any,
    on_protected: Any,
    on_sensitive_title: Any = None,
    seen_nodes: set[int] | None = None,
    depth: int = 0,
) -> None:
    if node is None or depth > 64:
        return
    visited = seen_nodes if seen_nodes is not None else set()
    current = node
    while current is not None:
        try:
            marker = id(current)
        except Exception:
            return
        if marker in visited:
            return
        visited.add(marker)
        try:
            has_uri, protected = _action_flags(current.get("/A"))
            if has_uri:
                on_uri()
            if protected or "/AA" in current:
                on_protected()
            if on_sensitive_title is not None:
                title = str(current.get("/Title") or "")
                if _SENSITIVE_OUTLINE_RE.search(title):
                    on_sensitive_title()
            first = current.get("/First")
            if first is not None:
                _walk_outline_actions(
                    first,
                    on_uri=on_uri,
                    on_protected=on_protected,
                    on_sensitive_title=on_sensitive_title,
                    seen_nodes=visited,
                    depth=depth + 1,
                )
            current = current.get("/Next")
        except Exception:
            return


def _inspect_reader_structure(context: InspectionContext, reader: Any) -> None:
    seen: set[str] = set()

    def add_once(category: MarkCategory, kind: str, *, reason: ReasonCode | None = None) -> None:
        key = f"{category.value}:{kind}"
        if key in seen:
            return
        seen.add(key)
        _add_hidden(context, kind, category=category, reason=reason)

    def add_protected(kind: str = "pdf_active_content") -> None:
        add_once(MarkCategory.PROTECTED, kind, reason=ReasonCode.PROTECTED_MARK)

    metadata = getattr(reader, "metadata", None)
    if metadata:
        try:
            keys = sorted(str(key) for key in metadata.keys())
        except Exception:
            keys = []
        context.metadata_summary["pdf_info_key_count"] = str(len(keys))
        if keys:
            add_once(MarkCategory.DOC_METADATA, "pdf_info_dictionary")
    root = None
    try:
        root = reader.trailer.get("/Root")
        root = root.get_object() if hasattr(root, "get_object") else root
    except Exception:
        root = None
    if root is not None and hasattr(root, "get"):
        if "/OCProperties" in root:
            add_once(MarkCategory.HIDDEN_CONTENT, "optional_content")
        if "/AcroForm" in root:
            add_once(MarkCategory.HIDDEN_CONTENT, "acroform")
            acroform_obj = _resolve(root.get("/AcroForm"))
            if hasattr(acroform_obj, "get") and acroform_obj.get("/Fields"):
                add_once(MarkCategory.HIDDEN_CONTENT, "acroform_fields")
        if "/OpenAction" in root or "/AA" in root:
            add_protected()
        names = root.get("/Names")
        if names is not None:
            names_obj = _resolve(names)
            if hasattr(names_obj, "get") and "/EmbeddedFiles" in names_obj:
                add_once(MarkCategory.HIDDEN_CONTENT, "embedded_files")
        has_uri, protected = _action_flags(root.get("/A"))
        if has_uri:
            add_once(MarkCategory.CODE_ID, "pdf_external_uri")
        if protected:
            add_protected()
        outlines = root.get("/Outlines")
        if outlines is not None:
            _walk_outline_actions(
                _resolve(outlines),
                on_uri=lambda: add_once(MarkCategory.CODE_ID, "pdf_external_uri"),
                on_protected=add_protected,
                on_sensitive_title=lambda: add_once(
                    MarkCategory.HIDDEN_CONTENT, "pdf_outline_sensitive_text"
                ),
            )
    try:
        pages = reader.pages
    except Exception:
        pages = []
    for page_index, page in enumerate(pages):
        try:
            if page.get("/AA") is not None:
                add_protected("pdf_additional_action")
            has_uri, protected = _action_flags(page.get("/A"))
            if has_uri:
                add_once(MarkCategory.CODE_ID, "pdf_external_uri")
            if protected:
                add_protected()
            annots = page.get("/Annots")
        except Exception:
            annots = None
        if not annots:
            continue
        try:
            iterable = list(_resolve(annots))
        except TypeError:
            continue
        for item in iterable:
            annotation = _resolve(item)
            if not hasattr(annotation, "get"):
                continue
            subtype = str(annotation.get("/Subtype", ""))
            if subtype in _ANNOT_HIDDEN_SUBTYPES:
                add_once(MarkCategory.HIDDEN_CONTENT, "pdf_annotation_attachment")
            elif subtype in _ANNOT_TEXT_SUBTYPES:
                add_once(MarkCategory.HIDDEN_CONTENT, "pdf_annotation_text")
            elif subtype == "/Link":
                add_once(MarkCategory.HIDDEN_CONTENT, "pdf_annotation_link")
            action = annotation.get("/A")
            if action is not None:
                action_obj = _resolve(action)
                if hasattr(action_obj, "get"):
                    if "/URI" in action_obj:
                        add_once(MarkCategory.CODE_ID, "pdf_external_uri")
                    action_type = str(action_obj.get("/S", ""))
                    if action_type in _ANNOT_ACTIONS:
                        add_protected()
            if "/AA" in annotation:
                add_protected("pdf_additional_action")
        context.metadata_summary["pdf_annotated_page_count"] = str(page_index + 1)


def inspect_pdf(
    path: Path,
    *,
    context: InspectionContext,
    cancel_token: CancelToken | None = None,
) -> DocumentAdapterResult:
    """Inspect a PDF using only pypdf (BSD-3) and pdfplumber (MIT)."""
    try:
        import pdfplumber
        import pypdf
    except ImportError as exc:
        return _missing_dependency(context, exc.name or "pypdf/pdfplumber")

    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    try:
        raw = path.read_bytes()
    except OSError:
        return _unsupported(context, "PDF cannot be read")
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()

    reader: Any = None
    encrypted = b"/Encrypt" in raw
    try:
        reader = pypdf.PdfReader(str(path), strict=False)
        encrypted = encrypted or bool(getattr(reader, "is_encrypted", False))
        try:
            encrypted = encrypted or "/Encrypt" in reader.trailer
        except Exception:
            pass
    except Exception:
        if encrypted:
            context.add_finding(
                MarkCategory.PROTECTED,
                detector_id=_DETECTOR_ID,
                reason=ReasonCode.PROTECTED_MARK,
                hidden_type="pdf_encryption",
            )
            return context.finalize(
                "pdf",
                (),
                force_block=True,
                extra_reason=ReasonCode.PROTECTED_MARK,
            )
        return _unsupported(context, "PDF structure cannot be parsed")

    if encrypted:
        context.add_finding(
            MarkCategory.PROTECTED,
            detector_id=_DETECTOR_ID,
            reason=ReasonCode.PROTECTED_MARK,
            hidden_type="pdf_encryption",
        )
        return context.finalize(
            "pdf",
            (),
            force_block=True,
            extra_reason=ReasonCode.PROTECTED_MARK,
        )

    try:
        page_count = len(reader.pages)
    except Exception:
        return _unsupported(context, "PDF page tree cannot be parsed")
    if page_count > MAX_PDF_PAGES:
        context.add_finding(
            MarkCategory.UNKNOWN_MARK,
            detector_id=_DETECTOR_ID,
            reason=ReasonCode.UNSUPPORTED_FORMAT,
        )
        context.metadata_summary["pdf_page_count"] = str(page_count)
        return context.finalize(
            "pdf",
            (),
            review_floor=True,
            extra_reason=ReasonCode.UNSUPPORTED_FORMAT,
        )

    _detect_raw_markers(context, raw)
    _inspect_reader_structure(context, reader)

    detector = CompositeSemanticDetector()
    blocks: list[Any] = []
    try:
        with pdfplumber.open(path) as document:
            for page_index, page in enumerate(document.pages):
                if cancel_token is not None:
                    cancel_token.raise_if_cancelled()
                page_blocks = _project_page(context, page, page_index=page_index)
                blocks.extend(page_blocks)
                for block in page_blocks:
                    detect_and_absorb_text(
                        context,
                        detector,
                        str(block.text),
                        source=context.source(page_index),
                    )
    except Exception:
        return _unsupported(context, "PDF text layer cannot be extracted")
    context.metadata_summary["pdf_page_count"] = str(page_count)
    return context.finalize("pdf", blocks)


def _detect_raw_markers(context: InspectionContext, raw: bytes) -> None:
    if raw.count(b"%%EOF") > 1 or b"/Prev" in raw:
        _add_hidden(context, "incremental_update")
    for marker, hidden_type in _HIDDEN_MARKERS:
        if marker in raw:
            _add_hidden(context, hidden_type)
    for marker, hidden_type in _PROTECTED_MARKERS:
        if marker in raw:
            _add_hidden(
                context,
                hidden_type,
                category=MarkCategory.PROTECTED,
                reason=ReasonCode.PROTECTED_MARK,
            )
    if b"/URI" in raw:
        _add_hidden(context, "pdf_external_uri", category=MarkCategory.CODE_ID)
    if any(marker in raw for marker in _METADATA_MARKERS):
        context.add_finding(
            MarkCategory.DOC_METADATA,
            detector_id=_DETECTOR_ID,
            hidden_type="pdf_xmp_metadata",
        )
        context.metadata_summary["pdf_xmp_present"] = "1"
    if b"/AA" in raw:
        _add_hidden(
            context,
            "pdf_additional_action",
            category=MarkCategory.PROTECTED,
            reason=ReasonCode.PROTECTED_MARK,
        )
    if _INVISIBLE_RENDER_RE.search(raw):
        _add_hidden(context, "pdf_invisible_text_render_mode")
    if _ANNOT_TEXT_RAW_RE.search(raw):
        _add_hidden(context, "pdf_annotation_text")
    if _ANNOT_LINK_RAW_RE.search(raw):
        _add_hidden(context, "pdf_annotation_link")
    for match in _OUTLINE_TITLE_RAW_RE.finditer(raw):
        try:
            title = match.group(1).decode("utf-8", "ignore")
        except Exception:
            continue
        if _SENSITIVE_OUTLINE_RE.search(title):
            _add_hidden(context, "pdf_outline_sensitive_text")
            break


def _unsupported(context: InspectionContext, message: str) -> DocumentAdapterResult:
    context.add_finding(
        MarkCategory.UNKNOWN_MARK,
        detector_id=_DETECTOR_ID,
        reason=ReasonCode.UNSUPPORTED_FORMAT,
        confidence=1.0,
    )
    return context.finalize(
        "pdf",
        (),
        force_block=True,
        extra_reason=ReasonCode.UNSUPPORTED_FORMAT,
    )
