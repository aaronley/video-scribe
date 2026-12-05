"""Secure DOCX inspection and whitelist projection (Track 3B)."""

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
    make_block,
    parse_hardened_xml,
    validate_zip_archive_safety,
)
from video_scribe.privacy.models import DocumentAdapterResult, PrivacyError
from video_scribe.privacy.semantic_engines import CompositeSemanticDetector
from video_scribe.schemas.document_ir import BlockType
from video_scribe.schemas.privacy import MarkCategory, ReasonCode

__all__ = ["inspect_docx"]

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_DETECTOR_ID = "privacy.documents.docx"
_STYLE_HEADING_RE = re.compile(r"heading\s*([1-6])", re.IGNORECASE)
_HEADER_FOOTER_RE = re.compile(r"word/(header|footer)\d*\.xml$", re.IGNORECASE)
_FIELD_EXTERNAL_TOKENS = ("INCLUDEPICTURE", "INCLUDETEXT", "HYPERLINK", "DDEAUTO", "DDE")
_SKIP_SUBTREES = frozenset(
    {
        _W + "del",
        _W + "moveFrom",
        _W + "rPrChange",
        _W + "delText",
        _W + "instrText",
    }
)
_DELETION_TAGS = (
    (_W + "del", "tracked_deletion"),
    (_W + "delText", "tracked_deletion"),
    (_W + "moveFrom", "tracked_move"),
    (_W + "rPrChange", "format_revision"),
)


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def _run_is_hidden(run: Any) -> bool:
    rpr = run.find(_W + "rPr")
    if rpr is None:
        return False
    return any(
        rpr.find(_W + tag) is not None
        for tag in ("vanish", "webHidden", "specVanish")
    )


def _fld_simple_is_external(field: Any) -> bool:
    instruction = str(field.get(_W + "instr") or "").upper()
    return any(token in instruction for token in _FIELD_EXTERNAL_TOKENS)


def _collect_visible_text(node: Any) -> str:
    tag = node.tag
    if tag in _SKIP_SUBTREES:
        return ""
    if tag == _W + "fldSimple" and _fld_simple_is_external(node):
        return ""
    if tag == _W + "r" and _run_is_hidden(node):
        return ""
    if tag == _W + "t":
        return node.text or ""
    if tag == _W + "tab":
        return "\t"
    if tag in {_W + "br", _W + "cr"}:
        return "\n"
    if tag == _W + "noBreakHyphen":
        return "-"
    if tag == _W + "softHyphen":
        return ""
    return "".join(_collect_visible_text(child) for child in node)


def _paragraph_heading_level(paragraph: Any) -> int | None:
    ppr = paragraph.find(_W + "pPr")
    if ppr is None:
        return None
    style = ppr.find(_W + "pStyle")
    if style is not None:
        style_id = str(style.get(_W + "val") or "")
        if style_id.casefold() == "title":
            return 1
        match = _STYLE_HEADING_RE.search(style_id)
        if match:
            return max(1, min(6, int(match.group(1))))
    outline = ppr.find(_W + "outlineLvl")
    if outline is not None:
        try:
            return max(1, min(6, int(outline.get(_W + "val") or "0") + 1))
        except ValueError:
            return None
    return None


def _paragraph_is_list(paragraph: Any) -> bool:
    ppr = paragraph.find(_W + "pPr")
    return ppr is not None and ppr.find(_W + "numPr") is not None


def _table_rows(table: Any) -> list[list[str]]:
    rows: list[list[str]] = []
    for row in table.findall(_W + "tr"):
        cells: list[str] = []
        for cell in row.findall(_W + "tc"):
            text = _collect_visible_text(cell).strip()
            cells.append(re.sub(r"[ \t]+", " ", text))
        if cells:
            rows.append(cells)
    return rows


def _walk_blocks(parent: Any, *, source_id: str, blocks: list[Any]) -> None:
    for child in parent:
        tag = child.tag
        if tag == _W + "p":
            text = _collect_visible_text(child).strip()
            if not text:
                continue
            level = _paragraph_heading_level(child)
            if level is not None:
                blocks.append(
                    make_block(
                        block_id=f"{source_id}_b{len(blocks):04d}",
                        block_type=BlockType.HEADING,
                        text=text,
                        heading_level=level,
                    )
                )
            else:
                blocks.append(
                    make_block(
                        block_id=f"{source_id}_b{len(blocks):04d}",
                        block_type=(
                            BlockType.LIST
                            if _paragraph_is_list(child)
                            else BlockType.PARAGRAPH
                        ),
                        text=text,
                    )
                )
        elif tag == _W + "tbl":
            rows = _table_rows(child)
            if not rows:
                continue
            blocks.append(
                make_block(
                    block_id=f"{source_id}_b{len(blocks):04d}",
                    block_type=BlockType.TABLE,
                    text="\n".join("\t".join(row) for row in rows),
                    table_headers=rows[0],
                    table_rows=rows[1:],
                )
            )
        elif tag == _W + "sdt":
            content = child.find(_W + "sdtContent")
            if content is not None:
                _walk_blocks(content, source_id=source_id, blocks=blocks)


def _count_properties(data: bytes) -> int:
    return count_property_elements(parse_hardened_xml(data, label="docProps XML"))


def _external_relationship_count(data: bytes) -> int:
    root = parse_hardened_xml(data, label="relationship XML")
    count = 0
    for element in root.iter():
        if not isinstance(element.tag, str) or _local(element.tag) != "Relationship":
            continue
        if str(element.get("TargetMode") or "").casefold() == "external":
            count += 1
    return count


def _inspect_archive(context: InspectionContext, path: Path, names: list[str]) -> bool:
    lowered = [name.casefold() for name in names]
    protected = path.suffix.casefold() == ".docm"
    if any(
        name == "word/vbaproject.bin"
        or name.endswith("vbadata.xml")
        or name.startswith("word/vbaproject")
        for name in lowered
    ):
        protected = True
    context.metadata_summary["docx_entry_count"] = str(len(names))
    try:
        with zipfile.ZipFile(path) as archive:
            name_map = {n.casefold(): n for n in archive.namelist()}
            ct_name = name_map.get("[content_types].xml")
            if ct_name is not None:
                content_types = archive.read(ct_name)
                lowered_types = content_types.lower()
                if b"macroenabled" in lowered_types or b"vbaproject" in lowered_types:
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
                    hidden_type="docx_document_properties",
                )
                context.metadata_summary["docx_property_count"] = str(prop_count)
            external_rels = 0
            for name in archive.namelist():
                if not name.casefold().endswith(".rels"):
                    continue
                external_rels += _external_relationship_count(archive.read(name))
            if external_rels:
                context.add_finding(
                    MarkCategory.CODE_ID,
                    detector_id=_DETECTOR_ID,
                    hidden_type="docx_external_relationship",
                )
                context.metadata_summary["docx_external_relationship_count"] = str(
                    external_rels
                )
    except (KeyError, OSError, zipfile.BadZipFile):
        return True

    hidden_entry_groups: list[tuple[str, tuple[str, ...]]] = [
        ("word_comments", ("word/comments.xml",)),
        ("word_footnotes", ("word/footnotes.xml",)),
        ("word_endnotes", ("word/endnotes.xml",)),
        ("word_embeddings", ("word/embeddings/",)),
        ("word_activex", ("word/activex/",)),
        ("custom_xml", ("customxml/",)),
        ("word_glossary", ("word/glossary/",)),
    ]
    for hidden_type, prefixes in hidden_entry_groups:
        if any(
            any(name.startswith(prefix) for prefix in prefixes) for name in lowered
        ):
            context.add_finding(
                MarkCategory.HIDDEN_CONTENT,
                detector_id=_DETECTOR_ID,
                hidden_type=hidden_type,
            )
    if any(_HEADER_FOOTER_RE.match(name) for name in lowered):
        context.add_finding(
            MarkCategory.HIDDEN_CONTENT,
            detector_id=_DETECTOR_ID,
            hidden_type="word_headers_footers",
        )
    if any(name.startswith("word/vbaproject") for name in lowered):
        context.add_finding(
            MarkCategory.PROTECTED,
            detector_id=_DETECTOR_ID,
            reason=ReasonCode.PROTECTED_MARK,
            hidden_type="docx_vba_macro",
        )
    elif protected:
        context.add_finding(
            MarkCategory.PROTECTED,
            detector_id=_DETECTOR_ID,
            reason=ReasonCode.PROTECTED_MARK,
            hidden_type="docx_macro_enabled",
        )
    return protected


def _report_hidden_body_markers(context: InspectionContext, body: Any) -> None:
    counts: dict[str, int] = {}
    for tag, hidden_type in _DELETION_TAGS:
        count = sum(1 for _ in body.iter(tag))
        if count:
            counts[hidden_type] = counts.get(hidden_type, 0) + count
    hidden_runs = sum(1 for run in body.iter(_W + "r") if _run_is_hidden(run))
    if hidden_runs:
        counts["hidden_run"] = hidden_runs
    insertions = sum(1 for _ in body.iter(_W + "ins"))
    if insertions:
        counts["tracked_insertion"] = insertions
    moves = sum(1 for _ in body.iter(_W + "moveTo"))
    if moves:
        counts["tracked_move"] = counts.get("tracked_move", 0) + moves
    instructions = "".join(
        str(node.text or "") for node in body.iter(_W + "instrText")
    ).upper()
    fields = "".join(
        str(node.get(_W + "instr") or "") for node in body.iter(_W + "fldSimple")
    ).upper()
    field_payload = f"{instructions} {fields}"
    if "HYPERLINK" in field_payload:
        context.add_finding(
            MarkCategory.CODE_ID,
            detector_id=_DETECTOR_ID,
            hidden_type="external_hyperlink",
        )
    if any(
        token in field_payload
        for token in ("INCLUDEPICTURE", "INCLUDETEXT", "DDEAUTO", "DDE")
    ):
        counts["external_field"] = 1
    for hidden_type, count in counts.items():
        context.add_finding(
            MarkCategory.HIDDEN_CONTENT,
            detector_id=_DETECTOR_ID,
            hidden_type=hidden_type,
        )
        context.metadata_summary[f"docx_{hidden_type}_count"] = str(count)


def inspect_docx(
    path: Path,
    *,
    context: InspectionContext,
    cancel_token: CancelToken | None = None,
) -> DocumentAdapterResult:
    """Inspect a DOCX archive and project only visible body content."""
    try:
        names, _guard_findings = validate_zip_archive_safety(
            path, cancel_token=cancel_token
        )
    except PrivacyError as exc:
        return archive_rejected_result(context, "docx", exc)
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()

    protected = _inspect_archive(context, path, names)
    try:
        with zipfile.ZipFile(path) as archive:
            body_name = next(
                (
                    name
                    for name in archive.namelist()
                    if name.casefold() == "word/document.xml"
                ),
                None,
            )
            if body_name is None:
                raise KeyError("word/document.xml")
            document_xml = archive.read(body_name)
    except (KeyError, OSError, zipfile.BadZipFile):
        return archive_rejected_result(
            context, "docx", PrivacyError("DOCX body is missing")
        )
    try:
        root = parse_hardened_xml(document_xml, label="word/document.xml")
    except PrivacyError as exc:
        return archive_rejected_result(context, "docx", exc)
    body = root.find(_W + "body")
    if body is None:
        return archive_rejected_result(
            context, "docx", PrivacyError("DOCX body is missing")
        )

    _report_hidden_body_markers(context, body)
    blocks: list[Any] = []
    _walk_blocks(body, source_id=context.source_id, blocks=blocks)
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
    return context.finalize("docx", blocks, force_block=protected)
