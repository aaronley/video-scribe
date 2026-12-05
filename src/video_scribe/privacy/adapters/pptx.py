"""Secure PPTX inspection and whitelist projection (Track 3B)."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any

from video_scribe.cancellation import CancelToken
from video_scribe.privacy._shared import count_property_elements
from video_scribe.privacy.adapters.base import (
    InspectionContext,
    archive_rejected_result,
    detect_and_absorb_text,
    detector_unavailable_result,
    make_block,
    parse_hardened_xml,
    validate_zip_archive_safety,
)
from video_scribe.privacy.models import DocumentAdapterResult, PrivacyError
from video_scribe.privacy.semantic_engines import CompositeSemanticDetector
from video_scribe.schemas.document_ir import BlockType
from video_scribe.schemas.privacy import MarkCategory, ReasonCode

__all__ = ["inspect_pptx"]

_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_DETECTOR_ID = "privacy.documents.pptx"
_TITLE_PLACEHOLDERS = frozenset({"TITLE", "CENTER_TITLE"})
_SENSITIVE_TEXT_RE = re.compile(
    r"(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|\b(?:confidential|internal only|do not distribute|trade secret)\b)",
    re.IGNORECASE,
)


def _layout_has_sensitive_text(data: bytes) -> bool:
    root = parse_hardened_xml(data, label="slide layout XML")
    for node in root.iter(_A + "t"):
        if node.text and _SENSITIVE_TEXT_RE.search(node.text):
            return True
    return False


def _count_properties(data: bytes) -> int:
    return count_property_elements(parse_hardened_xml(data, label="docProps XML"))


def _external_relationship_count(data: bytes) -> int:
    root = parse_hardened_xml(data, label="relationship XML")
    count = 0
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        if element.tag.rsplit("}", 1)[-1] != "Relationship":
            continue
        if str(element.get("TargetMode") or "").casefold() == "external":
            count += 1
    return count


def _inspect_archive(context: InspectionContext, path: Path, names: list[str]) -> bool:
    lowered = [name.casefold() for name in names]
    protected = path.suffix.casefold() == ".pptm"
    if any(name.startswith("ppt/vbaproject") for name in lowered):
        protected = True
    context.metadata_summary["pptx_entry_count"] = str(len(names))
    hidden_groups: list[tuple[str, tuple[str, ...]]] = [
        ("pptx_notes_slides", ("ppt/notesslides/",)),
        ("pptx_comments", ("ppt/comments/", "ppt/commentauthors.xml")),
        ("pptx_embeddings", ("ppt/embeddings/",)),
        ("pptx_charts", ("ppt/charts/",)),
        ("pptx_activex", ("ppt/activex/",)),
        ("pptx_tags", ("ppt/tags/",)),
        ("pptx_media", ("ppt/media/",)),
    ]
    for hidden_type, prefixes in hidden_groups:
        if any(any(name.startswith(prefix) for prefix in prefixes) for name in lowered):
            context.add_finding(
                MarkCategory.HIDDEN_CONTENT,
                detector_id=_DETECTOR_ID,
                hidden_type=hidden_type,
            )
    try:
        with zipfile.ZipFile(path) as archive:
            name_map = {n.casefold(): n for n in archive.namelist()}
            ct_name = name_map.get("[content_types].xml")
            if ct_name is not None:
                content_types = archive.read(ct_name)
                if b"macroenabled" in content_types.lower():
                    protected = True
            prop_count = 0
            for prop_key in ("docprops/core.xml", "docprops/app.xml", "docprops/custom.xml"):
                actual_prop = name_map.get(prop_key)
                if actual_prop is not None:
                    prop_count += _count_properties(archive.read(actual_prop))
            if prop_count:
                context.add_finding(
                    MarkCategory.DOC_METADATA,
                    detector_id=_DETECTOR_ID,
                    hidden_type="pptx_document_properties",
                )
                context.metadata_summary["pptx_property_count"] = str(prop_count)
            external_rels = 0
            for name in archive.namelist():
                if name.casefold().endswith(".rels"):
                    external_rels += _external_relationship_count(archive.read(name))
            if external_rels:
                context.add_finding(
                    MarkCategory.CODE_ID,
                    detector_id=_DETECTOR_ID,
                    hidden_type="pptx_external_relationship",
                )
                context.metadata_summary["pptx_external_relationship_count"] = str(
                    external_rels
                )
            layout_hits = 0
            for name in archive.namelist():
                lowered_name = name.casefold()
                if not lowered_name.endswith(".xml"):
                    continue
                if not (
                    lowered_name.startswith("ppt/slidemasters/")
                    or lowered_name.startswith("ppt/slidelayouts/")
                ):
                    continue
                if _layout_has_sensitive_text(archive.read(name)):
                    layout_hits += 1
            if layout_hits:
                context.add_finding(
                    MarkCategory.HIDDEN_CONTENT,
                    detector_id=_DETECTOR_ID,
                    hidden_type="pptx_layout_sensitive_text",
                )
                context.metadata_summary["pptx_layout_sensitive_count"] = str(
                    layout_hits
                )
    except (KeyError, OSError, zipfile.BadZipFile, PrivacyError):
        return True
    if protected:
        context.add_finding(
            MarkCategory.PROTECTED,
            detector_id=_DETECTOR_ID,
            reason=ReasonCode.PROTECTED_MARK,
            hidden_type="pptx_macro",
        )
    return protected


def _hidden_slide_ids(path: Path) -> set[int]:
    hidden: set[int] = set()
    try:
        with zipfile.ZipFile(path) as archive:
            presentation_name = next(
                (
                    name
                    for name in archive.namelist()
                    if name.casefold() == "ppt/presentation.xml"
                ),
                None,
            )
            if presentation_name is None:
                raise KeyError("ppt/presentation.xml")
            root = parse_hardened_xml(
                archive.read(presentation_name),
                label="ppt/presentation.xml",
            )
    except (KeyError, OSError, zipfile.BadZipFile, PrivacyError):
        return hidden
    for slide_id in root.iter(_P + "sldId"):
        if str(slide_id.get("show") or "").casefold() in {"0", "false"}:
            try:
                hidden.add(int(slide_id.get("id") or ""))
            except (TypeError, ValueError):
                continue
    return hidden


def _slide_element_is_hidden(slide: Any) -> bool:
    try:
        show = slide.element.get("show")
    except Exception:
        return False
    return str(show or "").casefold() in {"0", "false"}


def _is_title_shape(shape: Any) -> bool:
    try:
        if not shape.is_placeholder:
            return False
        placeholder_type = shape.placeholder_format.type
        return str(getattr(placeholder_type, "name", placeholder_type)).upper() in (
            _TITLE_PLACEHOLDERS
        )
    except Exception:
        return False


def _shape_is_off_slide(shape: Any, width: int, height: int) -> bool:
    try:
        left = shape.left
        top = shape.top
    except Exception:
        return False
    if left is None or top is None:
        return False
    return int(left) < 0 or int(top) < 0 or int(left) >= width or int(top) >= height


def _shape_paragraphs(shape: Any) -> list[str]:
    try:
        if not shape.has_text_frame:
            return []
        return [
            paragraph.text.strip()
            for paragraph in shape.text_frame.paragraphs
            if paragraph.text.strip()
        ]
    except Exception:
        return []


def _shape_table_rows(shape: Any) -> list[list[str]]:
    try:
        if not shape.has_table:
            return []
        rows: list[list[str]] = []
        for row in shape.table.rows:
            cells = [str(cell.text).strip() for cell in row.cells]
            if cells:
                rows.append(cells)
        return rows
    except Exception:
        return []


def _project_slide(
    context: InspectionContext,
    slide: Any,
    *,
    slide_index: int,
    width: int,
    height: int,
) -> list[Any]:
    blocks: list[Any] = []
    title_shape = None
    try:
        title_shape = slide.shapes.title
    except Exception:
        title_shape = None
    title_id = getattr(title_shape, "shape_id", None)

    for shape in slide.shapes:
        if _shape_is_off_slide(shape, width, height):
            context.add_finding(
                MarkCategory.HIDDEN_CONTENT,
                detector_id=_DETECTOR_ID,
                page_index=slide_index,
                hidden_type="pptx_off_slide_shape",
            )
            continue
        is_title = getattr(shape, "shape_id", None) == title_id or _is_title_shape(shape)
        paragraphs = _shape_paragraphs(shape)
        if is_title and paragraphs:
            blocks.append(
                make_block(
                    block_id=f"{context.source_id}_s{slide_index:03d}_b{len(blocks):03d}",
                    block_type=BlockType.HEADING,
                    text=" ".join(paragraphs),
                    heading_level=1,
                )
            )
            continue
        for paragraph in paragraphs:
            blocks.append(
                make_block(
                    block_id=f"{context.source_id}_s{slide_index:03d}_b{len(blocks):03d}",
                    block_type=BlockType.PARAGRAPH,
                    text=paragraph,
                )
            )
        rows = _shape_table_rows(shape)
        if rows:
            blocks.append(
                make_block(
                    block_id=f"{context.source_id}_s{slide_index:03d}_b{len(blocks):03d}",
                    block_type=BlockType.TABLE,
                    text="\n".join("\t".join(row) for row in rows),
                    table_headers=rows[0],
                    table_rows=rows[1:],
                )
            )
    return blocks


def inspect_pptx(
    path: Path,
    *,
    context: InspectionContext,
    cancel_token: CancelToken | None = None,
) -> DocumentAdapterResult:
    """Inspect a PPTX archive and project only visible slide text."""
    try:
        names, _guard_findings = validate_zip_archive_safety(
            path, cancel_token=cancel_token
        )
    except PrivacyError as exc:
        return archive_rejected_result(context, "pptx", exc)
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()

    protected = _inspect_archive(context, path, names)
    if protected:
        return context.finalize("pptx", (), force_block=True)

    try:
        from pptx import Presentation
    except ImportError as exc:
        return detector_unavailable_result(
            "pptx",
            exc.name or "python-pptx",
            job_id=context.job_id,
            source_id=context.source_id,
            policy_engine=context.policy_engine,
            source_classification=context.source_classification,
        )

    hidden_ids = _hidden_slide_ids(path)
    try:
        presentation = Presentation(str(path))
    except Exception:
        return archive_rejected_result(
            context, "pptx", PrivacyError("PPTX structure cannot be parsed")
        )
    width = int(getattr(presentation, "slide_width", 0) or 0)
    height = int(getattr(presentation, "slide_height", 0) or 0)
    detector = CompositeSemanticDetector()
    blocks: list[Any] = []
    for slide_index, slide in enumerate(presentation.slides):
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        slide_id = int(getattr(slide, "slide_id", -1))
        if slide_id in hidden_ids or _slide_element_is_hidden(slide):
            context.add_finding(
                MarkCategory.HIDDEN_CONTENT,
                detector_id=_DETECTOR_ID,
                page_index=slide_index,
                hidden_type="pptx_hidden_slide",
            )
            continue
        slide_blocks = _project_slide(
            context,
            slide,
            slide_index=slide_index,
            width=width,
            height=height,
        )
        blocks.extend(slide_blocks)
        for block in slide_blocks:
            detect_and_absorb_text(
                context,
                detector,
                str(block.text),
                source=context.source(slide_index),
            )
    context.metadata_summary["pptx_slide_count"] = str(len(presentation.slides))
    return context.finalize("pptx", blocks)
