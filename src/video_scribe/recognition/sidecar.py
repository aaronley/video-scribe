"""Pure-offline OCR / layout HTTP sidecar adapter and response normalizer."""

from __future__ import annotations

import base64
import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

from lxml import etree
from lxml import html as lxml_html
from PIL import Image
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from video_scribe.config import PrivacyConfig, RecognitionConfig
from video_scribe.ingest.enhance import enhance_pil_image
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.privacy.gateway import (
    PrivacyGateway,
    create_passthrough_async_client,
    create_passthrough_sync_client,
)
from video_scribe.privacy.models import (
    PreparedFrameArtifact,
    PrivacyContext,
    PrivacyDecision,
    PrivacyError,
    PrivacyPolicyError,
)
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.recognition.openai_vlm import (
    VLMHealthCheck,
    VLMResponseError,
    _is_retryable_exception,
    _model_is_available,
    _parse_gfm_table,
    _privacy_offline_error,
    _redact_secret,
    _strip_code_fence,
    _strip_math_delimiters,
    build_auth_headers,
    canonical_json_bytes,
    dispatch_privacy_async,
    frozen_bytes_to_data_uri,
    is_local_endpoint,
    prepare_privacy_payload,
    recognition_is_configured,
)
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    FigureType,
    NormBBox,
    ProvenanceRef,
)
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
)
from video_scribe.schemas.video import KeyframeRecord

SIDECAR_REQUEST_SCHEMA = "video-scribe-sidecar/1.0"

__all__ = [
    "SIDECAR_REQUEST_SCHEMA",
    "SidecarRecognizer",
    "check_sidecar_endpoint",
    "normalize_sidecar_response",
    "normalize_sidecar_root_url",
    "parse_html_table_to_markdown",
]

_HEALTHY_STATUSES = frozenset({"ok", "healthy", "ready"})
_VALID_BBOX_UNITS = frozenset({"norm", "norm1000", "pixel"})
_HTML_TABLE_RE = re.compile(r"<table\b", re.IGNORECASE)

_FORMAT_A_TYPE_MAP: dict[str, BlockType] = {
    "heading": BlockType.HEADING,
    "title": BlockType.HEADING,
    "section": BlockType.HEADING,
    "h1": BlockType.HEADING,
    "h2": BlockType.HEADING,
    "h3": BlockType.HEADING,
    "h4": BlockType.HEADING,
    "h5": BlockType.HEADING,
    "h6": BlockType.HEADING,
    "paragraph": BlockType.PARAGRAPH,
    "text": BlockType.PARAGRAPH,
    "body": BlockType.PARAGRAPH,
    "list": BlockType.LIST,
    "bullets": BlockType.LIST,
    "bullet_list": BlockType.LIST,
    "numbered_list": BlockType.LIST,
    "table": BlockType.TABLE,
    "code": BlockType.CODE,
    "code_block": BlockType.CODE,
    "equation": BlockType.EQUATION,
    "formula": BlockType.EQUATION,
    "math": BlockType.EQUATION,
    "figure": BlockType.FIGURE,
    "image": BlockType.FIGURE,
    "diagram": BlockType.FIGURE,
    "chart": BlockType.FIGURE,
    "callout": BlockType.CALLOUT,
    "note": BlockType.CALLOUT,
    "warning": BlockType.CALLOUT,
    "footnote": BlockType.FOOTNOTE,
}

_FORMAT_B_TYPE_MAP: dict[str, BlockType] = {
    "title": BlockType.HEADING,
    "header": BlockType.HEADING,
    "text": BlockType.PARAGRAPH,
    "paragraph": BlockType.PARAGRAPH,
    "list": BlockType.LIST,
    "table": BlockType.TABLE,
    "equation": BlockType.EQUATION,
    "interline_equation": BlockType.EQUATION,
    "code": BlockType.CODE,
    "image": BlockType.FIGURE,
    "figure": BlockType.FIGURE,
    "footnote": BlockType.FOOTNOTE,
}

_FORMAT_C_TYPE_MAP: dict[str, tuple[BlockType, int | None, FigureType | None]] = {
    "doc_title": (BlockType.HEADING, 1, None),
    "paragraph_title": (BlockType.HEADING, 2, None),
    "title": (BlockType.HEADING, 2, None),
    "section_title": (BlockType.HEADING, 2, None),
    "text": (BlockType.PARAGRAPH, None, None),
    "paragraph": (BlockType.PARAGRAPH, None, None),
    "list": (BlockType.PARAGRAPH, None, None),
    "figure_title": (BlockType.PARAGRAPH, None, None),
    "table_title": (BlockType.PARAGRAPH, None, None),
    "table": (BlockType.TABLE, None, None),
    "display_formula": (BlockType.EQUATION, None, None),
    "formula": (BlockType.EQUATION, None, None),
    "equation": (BlockType.EQUATION, None, None),
    "code": (BlockType.CODE, None, None),
    "figure": (BlockType.FIGURE, None, FigureType.OTHER),
    "image": (BlockType.FIGURE, None, FigureType.OTHER),
    "chart": (BlockType.FIGURE, None, FigureType.CHART),
    "diagram": (BlockType.FIGURE, None, FigureType.DIAGRAM),
}

_FIGURE_TYPES: dict[str, FigureType] = {member.value: member for member in FigureType}


class _RetryableSidecarError(VLMResponseError):
    """Internal marker for HTTP 429/5xx responses that tenacity should retry."""


def _sanitize_error_text(text: str, api_key: str) -> str:
    """Scrub configured secrets and Bearer tokens from error strings."""
    cleaned = redact_secrets(text, [api_key] if api_key else [])
    return _redact_secret(cleaned, api_key)


def normalize_sidecar_root_url(base_url: str) -> str:
    """Strip trailing slashes and an optional ``/v1`` suffix from a sidecar URL."""
    url = (base_url or "").strip().rstrip("/")
    if url.endswith("/v1") or url.endswith("/V1"):
        url = url[:-3].rstrip("/")
    return url


def _prepare_image_payload(image_path: Path, config: RecognitionConfig) -> tuple[str, int, int]:
    """Enhance/resize a keyframe in memory and return ``(base64_png, width, height)``."""
    with Image.open(image_path) as source:
        if source.mode in {"RGBA", "LA"} or (
            source.mode == "P" and "transparency" in source.info
        ):
            rgba = source.convert("RGBA")
            image = Image.new("RGB", rgba.size, (255, 255, 255))
            image.paste(rgba, mask=rgba.split()[-1])
        elif source.mode != "RGB":
            image = source.convert("RGB")
        else:
            image = source.copy()

    if config.photo_enhance != "off":
        enhanced, _result = enhance_pil_image(image, mode=config.photo_enhance)
        image = enhanced

    width, height = image.size
    longest = max(width, height)
    if longest > config.max_image_long_edge:
        scale = config.max_image_long_edge / float(longest)
        resized = (
            max(1, int(round(width * scale))),
            max(1, int(round(height * scale))),
        )
        image = image.resize(resized, Image.Resampling.LANCZOS)

    encoded_width, encoded_height = image.size
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return encoded, encoded_width, encoded_height


def _parse_span(raw_value: str | None, *, max_span: int) -> int:
    if raw_value is None:
        return 1
    try:
        parsed = int(raw_value.strip())
    except (TypeError, ValueError):
        return 1
    if parsed <= 0:
        return 1
    return min(max_span, parsed)


def _extract_html_cell_text(cell: Any) -> str:
    """Extract normalized single-line text from an ``lxml.html`` table cell."""
    parts: list[str] = []

    def _walk(node: Any) -> None:
        tag = str(getattr(node, "tag", "") or "").lower()
        if tag == "br":
            parts.append(" ")
        elif tag in {"p", "div", "li", "tr"} and parts:
            parts.append(" ")
        if node.text:
            parts.append(node.text)
        for child in node:
            _walk(child)
            if child.tail:
                parts.append(child.tail)

    _walk(cell)
    return " ".join("".join(parts).split())


def _collect_table_rows(table: Any) -> list[Any]:
    """Collect ``<tr>`` elements in thead -> body/direct -> tfoot order without nested tables."""
    thead_trs: list[Any] = []
    body_trs: list[Any] = []
    tfoot_trs: list[Any] = []

    for child in table:
        tag = str(getattr(child, "tag", "") or "").lower()
        if tag == "thead":
            thead_trs.extend(
                sub for sub in child if str(getattr(sub, "tag", "") or "").lower() == "tr"
            )
        elif tag == "tbody":
            body_trs.extend(
                sub for sub in child if str(getattr(sub, "tag", "") or "").lower() == "tr"
            )
        elif tag == "tfoot":
            tfoot_trs.extend(
                sub for sub in child if str(getattr(sub, "tag", "") or "").lower() == "tr"
            )
        elif tag == "tr":
            body_trs.append(child)

    return thead_trs + body_trs + tfoot_trs


def _format_gfm_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Format rectangular headers and rows into a GFM Markdown table with escaped pipes."""

    def _md_cell(value: str) -> str:
        collapsed = " ".join(value.replace("\r", " ").replace("\n", " ").split())
        return collapsed.replace("|", "\\|")

    width = max([len(headers), *(len(row) for row in rows)], default=0)
    if width == 0:
        return ""
    padded_headers = [_md_cell(cell) for cell in headers] + [""] * (width - len(headers))
    lines = [
        "| " + " | ".join(padded_headers) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for row in rows:
        padded_row = [_md_cell(cell) for cell in row] + [""] * (width - len(row))
        lines.append("| " + " | ".join(padded_row) + " |")
    return "\n".join(lines)


def _parse_html_table(raw_html: str) -> tuple[str, list[str], list[list[str]]]:
    """Parse an HTML ``<table>`` into ``(gfm_markdown, headers, rows)``."""
    snippet = (raw_html or "").strip()
    if not snippet:
        return "", [], []

    try:
        root = lxml_html.fromstring(snippet)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError, TypeError):
        return "", [], []

    table = root if str(getattr(root, "tag", "") or "").lower() == "table" else None
    if table is None:
        tables = root.xpath(".//table")
        if not tables:
            return "", [], []
        table = tables[0]

    ordered_trs = _collect_table_rows(table)
    if not ordered_trs:
        return "", [], []

    grid: list[list[str | None]] = []
    row_idx = 0
    for tr in ordered_trs:
        cells = [
            cell
            for cell in tr
            if str(getattr(cell, "tag", "") or "").lower() in {"th", "td"}
        ]
        if not cells:
            continue
        while len(grid) <= row_idx:
            grid.append([])

        col_idx = 0
        for cell in cells:
            while col_idx < len(grid[row_idx]) and grid[row_idx][col_idx] is not None:
                col_idx += 1
            colspan = _parse_span(cell.get("colspan"), max_span=64)
            rowspan = _parse_span(cell.get("rowspan"), max_span=1000)
            cell_text = _extract_html_cell_text(cell)

            for dr in range(rowspan):
                target_r = row_idx + dr
                while len(grid) <= target_r:
                    grid.append([])
                needed = col_idx + colspan
                if len(grid[target_r]) < needed:
                    grid[target_r].extend([None] * (needed - len(grid[target_r])))
                for dc in range(colspan):
                    target_c = col_idx + dc
                    if grid[target_r][target_c] is None:
                        grid[target_r][target_c] = cell_text

            col_idx += colspan
        row_idx += 1

    if not grid:
        return "", [], []

    width = max((len(row) for row in grid), default=0)
    if width == 0:
        return "", [], []

    rect_rows: list[list[str]] = [
        [cell if cell is not None else "" for cell in row] + [""] * (width - len(row))
        for row in grid
    ]
    headers = rect_rows[0]
    body_rows = rect_rows[1:]
    markdown = _format_gfm_table(headers, body_rows)
    return markdown, headers, body_rows


def parse_html_table_to_markdown(raw_html: str) -> str:
    """Parse an HTML ``<table>`` (expanding colspan/rowspan) into GFM Markdown."""
    markdown, _headers, _rows = _parse_html_table(raw_html)
    return markdown


def _parse_page_size(raw: Any) -> tuple[float, float] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            w, h = float(raw[0]), float(raw[1])
        except (TypeError, ValueError):
            return None
    elif isinstance(raw, Mapping):
        w_val = raw.get("width", raw.get("w"))
        h_val = raw.get("height", raw.get("h"))
        if w_val is None or h_val is None:
            return None
        try:
            w, h = float(w_val), float(h_val)
        except (TypeError, ValueError):
            return None
    else:
        return None
    if not (math.isfinite(w) and math.isfinite(h)) or w <= 0.0 or h <= 0.0:
        return None
    return (w, h)


def _extract_raw_bbox_coords(raw: Any) -> tuple[float, float, float, float] | None:
    if isinstance(raw, Mapping):
        if not all(key in raw for key in ("x1", "y1", "x2", "y2")):
            return None
        try:
            return (
                float(raw["x1"]),
                float(raw["y1"]),
                float(raw["x2"]),
                float(raw["y2"]),
            )
        except (TypeError, ValueError):
            return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return (
                float(raw[0]),
                float(raw[1]),
                float(raw[2]),
                float(raw[3]),
            )
        except (TypeError, ValueError):
            return None
    return None


def _normalize_bbox(
    raw_bbox: Any,
    *,
    explicit_unit: str | None,
    default_unit_when_gt1: str,
    page_size: tuple[float, float] | None,
    issues: list[str],
    context: str,
) -> NormBBox | None:
    coords = _extract_raw_bbox_coords(raw_bbox)
    if coords is None:
        issues.append(f"{context}: invalid bbox format, dropped")
        return None
    x1, y1, x2, y2 = coords
    if not all(math.isfinite(val) for val in coords):
        issues.append(f"{context}: non-finite bbox coordinates, dropped")
        return None

    unit: str
    if explicit_unit is not None:
        candidate = str(explicit_unit).strip().lower()
        if candidate in _VALID_BBOX_UNITS:
            unit = candidate
        else:
            issues.append(f"{context}: unknown bbox_unit {explicit_unit!r}, using fallback")
            unit = default_unit_when_gt1 if any(val > 1.0 for val in coords) else "norm"
    elif any(val > 1.0 for val in coords):
        unit = default_unit_when_gt1
    else:
        unit = "norm"

    if unit == "norm":
        nx1, ny1, nx2, ny2 = x1, y1, x2, y2
    elif unit == "norm1000":
        nx1, ny1, nx2, ny2 = x1 / 1000.0, y1 / 1000.0, x2 / 1000.0, y2 / 1000.0
    else:  # unit == "pixel"
        if page_size is None:
            issues.append(f"{context}: pixel bbox missing valid page_size, dropped")
            return None
        pw, ph = page_size
        nx1, ny1, nx2, ny2 = x1 / pw, y1 / ph, x2 / pw, y2 / ph

    cx1 = max(0.0, min(1.0, nx1))
    cy1 = max(0.0, min(1.0, ny1))
    cx2 = max(0.0, min(1.0, nx2))
    cy2 = max(0.0, min(1.0, ny2))
    if cx2 <= cx1 or cy2 <= cy1:
        issues.append(f"{context}: degenerate bbox after clamping, dropped")
        return None
    norm = NormBBox.from_raw(cx1, cy1, cx2, cy2)
    if norm is None:
        issues.append(f"{context}: degenerate bbox (span below minimum), dropped")
        return None
    return norm


def _stringify_text_parts(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(_stringify_text_parts(item))
        return out
    stripped = str(value).strip()
    return [stripped] if stripped else []


def _first_text(raw: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        if key not in raw:
            continue
        value = raw[key]
        if value is None:
            continue
        if isinstance(value, list):
            joined = "\n".join(_stringify_text_parts(value))
            if joined.strip():
                return joined
        else:
            text = str(value)
            if text.strip():
                return text
    return ""


def _clamp_heading_level(raw_level: Any, *, default: int = 2) -> int:
    if raw_level is None or isinstance(raw_level, bool):
        return default
    try:
        return max(1, min(6, int(raw_level)))
    except (TypeError, ValueError):
        return default


def _clamp_confidence(raw_conf: Any) -> float | None:
    if raw_conf is None or isinstance(raw_conf, bool):
        return None
    try:
        value = float(raw_conf)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return min(1.0, max(0.0, value))


def _resolve_unit_and_page_size(
    item: Mapping[str, Any],
    *,
    page: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
    bound_kf: KeyframeRecord | None,
    encoded_frame_sizes: Mapping[str, tuple[int, int]] | None,
) -> tuple[str | None, tuple[float, float] | None]:
    explicit_unit_raw = item.get("bbox_unit")
    if explicit_unit_raw is None and page is not None:
        explicit_unit_raw = page.get("bbox_unit")
    if explicit_unit_raw is None:
        explicit_unit_raw = payload.get("bbox_unit")
    explicit_unit = str(explicit_unit_raw).strip() if explicit_unit_raw is not None else None

    page_size = _parse_page_size(item.get("page_size"))
    if page_size is None and page is not None:
        page_size = _parse_page_size(page.get("page_size"))
    if page_size is None:
        page_size = _parse_page_size(payload.get("page_size"))
    if page_size is None and bound_kf is not None:
        if encoded_frame_sizes and bound_kf.frame_id in encoded_frame_sizes:
            ew, eh = encoded_frame_sizes[bound_kf.frame_id]
            if ew > 0 and eh > 0:
                page_size = (float(ew), float(eh))
        if page_size is None:
            page_size = (float(bound_kf.width), float(bound_kf.height))
    return explicit_unit, page_size


def _populate_table_fields(
    raw: Mapping[str, Any],
    candidate_text: str,
) -> tuple[str, list[str], list[list[str]]]:
    """Extract ``(gfm_text, table_headers, table_rows)`` from HTML/GFM/structured fields."""
    headers_raw = raw.get("headers", raw.get("table_headers"))
    rows_raw = raw.get("rows", raw.get("table_rows"))
    table_headers: list[str] = []
    table_rows: list[list[str]] = []

    if isinstance(headers_raw, list):
        table_headers = [" ".join(str(cell or "").split()) for cell in headers_raw]
    if isinstance(rows_raw, list):
        table_rows = [
            [" ".join(str(cell or "").split()) for cell in row]
            for row in rows_raw
            if isinstance(row, (list, tuple))
        ]

    if not table_headers and not table_rows and candidate_text.strip():
        if _HTML_TABLE_RE.search(candidate_text):
            md_text, table_headers, table_rows = _parse_html_table(candidate_text)
            if md_text:
                return md_text, table_headers, table_rows
        table_headers, table_rows = _parse_gfm_table(candidate_text)
        if table_headers or table_rows:
            return _format_gfm_table(table_headers, table_rows), table_headers, table_rows
        return candidate_text.strip(), [], []

    if table_headers or table_rows:
        gfm = _format_gfm_table(table_headers, table_rows)
        return (gfm or candidate_text.strip()), table_headers, table_rows
    return candidate_text.strip(), [], []


def _build_document_block(
    *,
    block_type: BlockType,
    text: str,
    heading_level: int | None = None,
    heading_numbering: str | None = None,
    code_language: str | None = None,
    table_headers: list[str] | None = None,
    table_rows: list[list[str]] | None = None,
    equation_display: bool = True,
    figure_type: FigureType | None = None,
    figure_bbox: NormBBox | None = None,
    figure_frame_id: str | None = None,
    mermaid_code: str | None = None,
    truncated_top: bool = False,
    truncated_bottom: bool = False,
    continued_from_prev: bool = False,
    provenance: ProvenanceRef,
    confidence: float | None = None,
    issues: list[str],
    context: str,
) -> DocumentBlock | None:
    headers = list(table_headers or [])
    rows = list(table_rows or [])
    if not text.strip() and block_type not in {BlockType.TABLE, BlockType.FIGURE}:
        issues.append(f"{context}: empty {block_type} text, skipped")
        return None
    if block_type == BlockType.TABLE and not headers and not rows:
        issues.append(f"{context}: table has no headers or rows, skipped")
        return None
    if block_type == BlockType.FIGURE and figure_bbox is None and not text.strip():
        issues.append(f"{context}: figure has neither bbox nor caption, skipped")
        return None

    try:
        return DocumentBlock(
            block_type=block_type,
            text=text,
            heading_level=heading_level,
            heading_numbering=heading_numbering,
            code_language=code_language,
            table_headers=headers,
            table_rows=rows,
            equation_display=equation_display,
            figure_type=figure_type,
            figure_bbox=figure_bbox,
            figure_frame_id=figure_frame_id,
            mermaid_code=mermaid_code,
            truncated_top=truncated_top,
            truncated_bottom=truncated_bottom,
            continued_from_prev=continued_from_prev,
            provenance=provenance,
            confidence=confidence,
        )
    except Exception as exc:
        issues.append(f"{context}: validation failed ({exc.__class__.__name__}), skipped")
        return None


def _resolve_page_keyframe(
    page_index: int,
    page: Mapping[str, Any],
    *,
    keyframes: Sequence[KeyframeRecord],
    by_frame_id: Mapping[str, KeyframeRecord],
    issues: list[str],
) -> KeyframeRecord | None:
    raw_frame_id = page.get("frame_id")
    if raw_frame_id is not None:
        if not isinstance(raw_frame_id, str) or raw_frame_id not in by_frame_id:
            raise ValueError(
                f"Page {page_index} references unknown frame_id {raw_frame_id!r}"
            )
        return by_frame_id[raw_frame_id]
    if not keyframes:
        return None
    if page_index < len(keyframes):
        return keyframes[page_index]
    issues.append(
        f"Page {page_index}: exceeded keyframe count ({len(keyframes)}), "
        f"bound to last frame {keyframes[-1].frame_id}"
    )
    return keyframes[-1]


def _resolve_item_keyframe(
    item: Mapping[str, Any],
    *,
    default_kf: KeyframeRecord | None,
    keyframes: Sequence[KeyframeRecord],
    by_frame_id: Mapping[str, KeyframeRecord],
) -> KeyframeRecord | None:
    raw_frame_id = item.get("frame_id")
    if raw_frame_id is not None:
        if not isinstance(raw_frame_id, str) or raw_frame_id not in by_frame_id:
            raise ValueError(f"Block references unknown frame_id {raw_frame_id!r}")
        return by_frame_id[raw_frame_id]
    raw_frame_index = item.get("frame_index", item.get("frame"))
    if (
        isinstance(raw_frame_index, int)
        and not isinstance(raw_frame_index, bool)
        and 0 <= raw_frame_index < len(keyframes)
    ):
        return keyframes[raw_frame_index]
    return default_kf


def _normalize_format_a(
    payload: Mapping[str, Any],
    *,
    keyframes: Sequence[KeyframeRecord],
    by_frame_id: Mapping[str, KeyframeRecord],
    batch_id: str,
    encoded_frame_sizes: Mapping[str, tuple[int, int]] | None,
    issues: list[str],
) -> list[DocumentBlock]:
    raw_blocks = payload.get("blocks")
    if not isinstance(raw_blocks, list):
        return []

    all_frame_ids = [kf.frame_id for kf in keyframes]
    ts_start = min((kf.timestamp_sec for kf in keyframes), default=0.0)
    ts_end = max((kf.timestamp_sec for kf in keyframes), default=0.0)
    default_kf = keyframes[0] if keyframes else None
    blocks: list[DocumentBlock] = []

    for pos, raw in enumerate(raw_blocks):
        context = f"Block {pos}"
        if not isinstance(raw, Mapping):
            issues.append(f"{context}: not a JSON object, skipped")
            continue
        type_key = str(raw.get("type") or raw.get("block_type") or "").strip().lower()
        block_type = _FORMAT_A_TYPE_MAP.get(type_key)
        if block_type is None:
            issues.append(f"{context}: unknown type {type_key!r}, skipped")
            continue

        item_kf = _resolve_item_keyframe(
            raw,
            default_kf=None,
            keyframes=keyframes,
            by_frame_id=by_frame_id,
        )
        size_kf = item_kf or default_kf
        explicit_unit, page_size = _resolve_unit_and_page_size(
            raw,
            page=None,
            payload=payload,
            bound_kf=size_kf,
            encoded_frame_sizes=encoded_frame_sizes,
        )

        text = _first_text(raw, ("text", "content"))
        heading_level: int | None = None
        heading_numbering: str | None = None
        code_language: str | None = None
        table_headers: list[str] = []
        table_rows: list[list[str]] = []
        figure_type: FigureType | None = None
        figure_bbox: NormBBox | None = None
        figure_frame_id: str | None = None
        mermaid_code: str | None = None

        raw_bbox_val = raw.get("bbox", raw.get("figure_bbox"))
        if raw_bbox_val is not None:
            norm_bbox = _normalize_bbox(
                raw_bbox_val,
                explicit_unit=explicit_unit,
                default_unit_when_gt1="norm",
                page_size=page_size,
                issues=issues,
                context=context,
            )
        else:
            norm_bbox = None

        if block_type == BlockType.HEADING:
            text = text.strip()
            if type_key in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                heading_level = int(type_key[1])
            else:
                heading_level = _clamp_heading_level(
                    raw.get("heading_level", raw.get("level", 2))
                )
            raw_num = raw.get("numbering", raw.get("heading_numbering"))
            heading_numbering = str(raw_num).strip() if raw_num else None
        elif block_type == BlockType.CODE:
            text = _strip_code_fence(text)
            lang = raw.get("language", raw.get("code_language"))
            code_language = str(lang).strip().lower() if lang else None
        elif block_type == BlockType.EQUATION:
            raw_latex = raw.get("latex")
            latex_text = "" if raw_latex is None else str(raw_latex)
            text = _strip_math_delimiters(text or latex_text)
        elif block_type == BlockType.TABLE:
            candidate = _first_text(raw, ("table_body", "html", "text", "content"))
            text, table_headers, table_rows = _populate_table_fields(raw, candidate)
        elif block_type == BlockType.FIGURE:
            if not text.strip():
                text = _first_text(raw, ("description", "caption"))
            text = text.strip()
            raw_fig_type = str(raw.get("figure_type") or "other").strip().lower()
            figure_type = _FIGURE_TYPES.get(raw_fig_type, FigureType.OTHER)
            figure_bbox = norm_bbox
            if figure_bbox is None and raw_bbox_val is None:
                issues.append(f"{context}: figure bbox missing")
            if figure_bbox is not None and size_kf is not None:
                figure_frame_id = size_kf.frame_id
            raw_mermaid = raw.get("mermaid_code")
            mermaid_code = str(raw_mermaid).strip() if raw_mermaid else None
        else:
            text = text.strip()

        if item_kf is not None:
            provenance = ProvenanceRef(
                frame_ids=[item_kf.frame_id],
                timestamp_start=item_kf.timestamp_sec,
                timestamp_end=item_kf.timestamp_sec,
                batch_id=batch_id or None,
            )
        else:
            provenance = ProvenanceRef(
                frame_ids=all_frame_ids,
                timestamp_start=ts_start,
                timestamp_end=ts_end,
                batch_id=batch_id or None,
            )

        block = _build_document_block(
            block_type=block_type,
            text=text,
            heading_level=heading_level,
            heading_numbering=heading_numbering,
            code_language=code_language,
            table_headers=table_headers,
            table_rows=table_rows,
            equation_display=bool(raw.get("display", True)),
            figure_type=figure_type,
            figure_bbox=figure_bbox,
            figure_frame_id=figure_frame_id,
            mermaid_code=mermaid_code,
            truncated_top=bool(raw.get("truncated_top", False)),
            truncated_bottom=bool(raw.get("truncated_bottom", False)),
            continued_from_prev=bool(raw.get("continued_from_prev", False)),
            provenance=provenance,
            confidence=_clamp_confidence(raw.get("confidence")),
            issues=issues,
            context=context,
        )
        if block is not None:
            blocks.append(block)
    return blocks


def _normalize_mineru_page(
    items: Sequence[Any],
    *,
    page: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
    bound_kf: KeyframeRecord | None,
    keyframes: Sequence[KeyframeRecord],
    by_frame_id: Mapping[str, KeyframeRecord],
    batch_id: str,
    encoded_frame_sizes: Mapping[str, tuple[int, int]] | None,
    issues: list[str],
    page_label: str,
) -> list[DocumentBlock]:
    blocks: list[DocumentBlock] = []
    for pos, raw in enumerate(items):
        context = f"{page_label} item {pos}"
        if not isinstance(raw, Mapping):
            issues.append(f"{context}: not a JSON object, skipped")
            continue
        type_key = str(raw.get("type") or raw.get("category") or "").strip().lower()
        block_type = _FORMAT_B_TYPE_MAP.get(type_key)
        if block_type is None:
            issues.append(f"{context}: unknown MinerU type {type_key!r}, skipped")
            continue

        item_kf = _resolve_item_keyframe(
            raw,
            default_kf=bound_kf,
            keyframes=keyframes,
            by_frame_id=by_frame_id,
        )
        explicit_unit, page_size = _resolve_unit_and_page_size(
            raw,
            page=page,
            payload=payload,
            bound_kf=item_kf,
            encoded_frame_sizes=encoded_frame_sizes,
        )

        raw_bbox_val = raw.get("bbox", raw.get("figure_bbox"))
        norm_bbox = (
            _normalize_bbox(
                raw_bbox_val,
                explicit_unit=explicit_unit,
                default_unit_when_gt1="norm1000",
                page_size=page_size,
                issues=issues,
                context=context,
            )
            if raw_bbox_val is not None
            else None
        )

        text = ""
        heading_level: int | None = None
        heading_numbering: str | None = None
        code_language: str | None = None
        table_headers: list[str] = []
        table_rows: list[list[str]] = []
        figure_type: FigureType | None = None
        figure_bbox: NormBBox | None = None
        figure_frame_id: str | None = None

        if block_type == BlockType.HEADING:
            text = _first_text(raw, ("text", "content", "title")).strip()
            heading_level = _clamp_heading_level(
                raw.get("text_level", raw.get("heading_level", raw.get("level"))),
                default=2,
            )
            raw_num = raw.get("numbering", raw.get("heading_numbering"))
            heading_numbering = str(raw_num).strip() if raw_num else None
        elif block_type == BlockType.CODE:
            text = _strip_code_fence(_first_text(raw, ("code_body", "text", "content")))
            lang = raw.get("language", raw.get("code_language", raw.get("sub_type")))
            code_language = str(lang).strip().lower() if lang else None
        elif block_type == BlockType.EQUATION:
            raw_eq = _first_text(raw, ("text", "latex", "content"))
            text = _strip_math_delimiters(raw_eq)
        elif block_type == BlockType.TABLE:
            candidate = _first_text(raw, ("table_body", "html", "text", "content"))
            text, table_headers, table_rows = _populate_table_fields(raw, candidate)
        elif block_type == BlockType.FIGURE:
            caption_parts = _stringify_text_parts(
                raw.get("img_caption", raw.get("image_caption"))
            )
            footnote_parts = _stringify_text_parts(
                raw.get("image_footnote", raw.get("img_footnote"))
            )
            combined_parts = caption_parts + footnote_parts
            if combined_parts:
                text = "\n".join(combined_parts)
            else:
                text = _first_text(raw, ("text", "description", "caption")).strip()
            raw_fig_type = str(raw.get("figure_type") or "other").strip().lower()
            figure_type = _FIGURE_TYPES.get(raw_fig_type, FigureType.OTHER)
            figure_bbox = norm_bbox
            if figure_bbox is None and raw_bbox_val is None:
                issues.append(f"{context}: figure bbox missing")
            if figure_bbox is not None and item_kf is not None:
                figure_frame_id = item_kf.frame_id
        else:
            text = _first_text(raw, ("text", "content")).strip()

        provenance = ProvenanceRef(
            frame_ids=[item_kf.frame_id] if item_kf is not None else [],
            timestamp_start=item_kf.timestamp_sec if item_kf is not None else 0.0,
            timestamp_end=item_kf.timestamp_sec if item_kf is not None else 0.0,
            batch_id=batch_id or None,
        )

        block = _build_document_block(
            block_type=block_type,
            text=text,
            heading_level=heading_level,
            heading_numbering=heading_numbering,
            code_language=code_language,
            table_headers=table_headers,
            table_rows=table_rows,
            equation_display=bool(raw.get("display", True)),
            figure_type=figure_type,
            figure_bbox=figure_bbox,
            figure_frame_id=figure_frame_id,
            truncated_top=bool(raw.get("truncated_top", False)),
            truncated_bottom=bool(raw.get("truncated_bottom", False)),
            continued_from_prev=bool(raw.get("continued_from_prev", False)),
            provenance=provenance,
            confidence=_clamp_confidence(raw.get("confidence", raw.get("score"))),
            issues=issues,
            context=context,
        )
        if block is not None:
            blocks.append(block)
    return blocks


def _normalize_paddle_page(
    elements: Sequence[Any],
    *,
    page: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
    bound_kf: KeyframeRecord | None,
    keyframes: Sequence[KeyframeRecord],
    by_frame_id: Mapping[str, KeyframeRecord],
    batch_id: str,
    encoded_frame_sizes: Mapping[str, tuple[int, int]] | None,
    issues: list[str],
    page_label: str,
) -> list[DocumentBlock]:
    blocks: list[DocumentBlock] = []
    for pos, raw in enumerate(elements):
        context = f"{page_label} element {pos}"
        if not isinstance(raw, Mapping):
            issues.append(f"{context}: not a JSON object, skipped")
            continue
        cat_key = str(
            raw.get("label")
            or raw.get("type")
            or raw.get("category")
            or raw.get("block_label")
            or ""
        ).strip().lower()
        spec = _FORMAT_C_TYPE_MAP.get(cat_key)
        if spec is None:
            issues.append(f"{context}: unknown element label {cat_key!r}, skipped")
            continue
        block_type, default_heading_level, default_fig_type = spec

        item_kf = _resolve_item_keyframe(
            raw,
            default_kf=bound_kf,
            keyframes=keyframes,
            by_frame_id=by_frame_id,
        )
        explicit_unit, page_size = _resolve_unit_and_page_size(
            raw,
            page=page,
            payload=payload,
            bound_kf=item_kf,
            encoded_frame_sizes=encoded_frame_sizes,
        )

        raw_bbox_val = raw.get("bbox", raw.get("figure_bbox"))
        norm_bbox = (
            _normalize_bbox(
                raw_bbox_val,
                explicit_unit=explicit_unit,
                default_unit_when_gt1="pixel",
                page_size=page_size,
                issues=issues,
                context=context,
            )
            if raw_bbox_val is not None
            else None
        )

        raw_text = _first_text(raw, ("content", "markdown", "text", "html"))
        heading_level: int | None = None
        heading_numbering: str | None = None
        code_language: str | None = None
        table_headers: list[str] = []
        table_rows: list[list[str]] = []
        figure_type: FigureType | None = None
        figure_bbox: NormBBox | None = None
        figure_frame_id: str | None = None
        text = raw_text

        if block_type == BlockType.HEADING:
            text = raw_text.strip()
            fallback_lvl = default_heading_level or 2
            heading_level = _clamp_heading_level(
                raw.get("heading_level", raw.get("level", raw.get("text_level"))),
                default=fallback_lvl,
            )
            raw_num = raw.get("numbering", raw.get("heading_numbering"))
            heading_numbering = str(raw_num).strip() if raw_num else None
        elif block_type == BlockType.CODE:
            text = _strip_code_fence(raw_text)
            lang = raw.get("language", raw.get("code_language"))
            code_language = str(lang).strip().lower() if lang else None
        elif block_type == BlockType.EQUATION:
            eq_source = raw_text or _first_text(raw, ("latex",))
            text = _strip_math_delimiters(eq_source)
        elif block_type == BlockType.TABLE:
            candidate = _first_text(raw, ("content", "markdown", "text", "html", "table_body"))
            text, table_headers, table_rows = _populate_table_fields(raw, candidate)
        elif block_type == BlockType.FIGURE:
            if not raw_text.strip():
                raw_text = _first_text(raw, ("description", "caption"))
            text = raw_text.strip()
            raw_fig_type = str(raw.get("figure_type") or "").strip().lower()
            figure_type = _FIGURE_TYPES.get(
                raw_fig_type, default_fig_type or FigureType.OTHER
            )
            figure_bbox = norm_bbox
            if figure_bbox is None and raw_bbox_val is None:
                issues.append(f"{context}: figure bbox missing")
            if figure_bbox is not None and item_kf is not None:
                figure_frame_id = item_kf.frame_id
        else:
            text = raw_text.strip()

        provenance = ProvenanceRef(
            frame_ids=[item_kf.frame_id] if item_kf is not None else [],
            timestamp_start=item_kf.timestamp_sec if item_kf is not None else 0.0,
            timestamp_end=item_kf.timestamp_sec if item_kf is not None else 0.0,
            batch_id=batch_id or None,
        )

        block = _build_document_block(
            block_type=block_type,
            text=text,
            heading_level=heading_level,
            heading_numbering=heading_numbering,
            code_language=code_language,
            table_headers=table_headers,
            table_rows=table_rows,
            equation_display=bool(raw.get("display", True)),
            figure_type=figure_type,
            figure_bbox=figure_bbox,
            figure_frame_id=figure_frame_id,
            truncated_top=bool(raw.get("truncated_top", False)),
            truncated_bottom=bool(raw.get("truncated_bottom", False)),
            continued_from_prev=bool(raw.get("continued_from_prev", False)),
            provenance=provenance,
            confidence=_clamp_confidence(raw.get("confidence", raw.get("score"))),
            issues=issues,
            context=context,
        )
        if block is not None:
            blocks.append(block)
    return blocks


def normalize_sidecar_response(
    payload: Mapping[str, Any],
    *,
    keyframes: Sequence[KeyframeRecord] = (),
    batch_id: str = "",
    batch_index: int = 0,
    model_name: str = "",
    encoded_frame_sizes: Mapping[str, tuple[int, int]] | None = None,
) -> BatchRecognitionResult:
    """Normalize Native IR, MinerU, or PaddleOCR-VL sidecar JSON into ``BatchRecognitionResult``."""
    if not isinstance(payload, Mapping):
        raise VLMResponseError("Sidecar payload must be a JSON object")

    issues: list[str] = []
    by_frame_id = {record.frame_id: record for record in keyframes}
    blocks: list[DocumentBlock] = []

    if isinstance(payload.get("blocks"), list):
        blocks = _normalize_format_a(
            payload,
            keyframes=keyframes,
            by_frame_id=by_frame_id,
            batch_id=batch_id,
            encoded_frame_sizes=encoded_frame_sizes,
            issues=issues,
        )
    elif isinstance(payload.get("content_list"), list):
        top_kf: KeyframeRecord | None = None
        if payload.get("frame_id") is not None:
            top_kf = _resolve_page_keyframe(
                0,
                payload,
                keyframes=keyframes,
                by_frame_id=by_frame_id,
                issues=issues,
            )
        elif keyframes:
            top_kf = keyframes[0]
        blocks = _normalize_mineru_page(
            payload["content_list"],
            page=payload,
            payload=payload,
            bound_kf=top_kf,
            keyframes=keyframes,
            by_frame_id=by_frame_id,
            batch_id=batch_id,
            encoded_frame_sizes=encoded_frame_sizes,
            issues=issues,
            page_label="Page 0",
        )
    elif isinstance(payload.get("pages"), list):
        for page_index, page in enumerate(payload["pages"]):
            if not isinstance(page, Mapping):
                issues.append(f"Page {page_index}: not a JSON object, skipped")
                continue
            bound_kf = _resolve_page_keyframe(
                page_index,
                page,
                keyframes=keyframes,
                by_frame_id=by_frame_id,
                issues=issues,
            )
            page_label = f"Page {page_index}"
            if isinstance(page.get("content_list"), list):
                blocks.extend(
                    _normalize_mineru_page(
                        page["content_list"],
                        page=page,
                        payload=payload,
                        bound_kf=bound_kf,
                        keyframes=keyframes,
                        by_frame_id=by_frame_id,
                        batch_id=batch_id,
                        encoded_frame_sizes=encoded_frame_sizes,
                        issues=issues,
                        page_label=page_label,
                    )
                )
            elif isinstance(page.get("elements"), list):
                blocks.extend(
                    _normalize_paddle_page(
                        page["elements"],
                        page=page,
                        payload=payload,
                        bound_kf=bound_kf,
                        keyframes=keyframes,
                        by_frame_id=by_frame_id,
                        batch_id=batch_id,
                        encoded_frame_sizes=encoded_frame_sizes,
                        issues=issues,
                        page_label=page_label,
                    )
                )
            elif isinstance(page.get("blocks"), list):
                page_keyframes = [bound_kf] if bound_kf is not None else list(keyframes)
                blocks.extend(
                    _normalize_format_a(
                        page,
                        keyframes=page_keyframes,
                        by_frame_id=by_frame_id,
                        batch_id=batch_id,
                        encoded_frame_sizes=encoded_frame_sizes,
                        issues=issues,
                    )
                )
            else:
                issues.append(
                    f"{page_label}: missing 'content_list', 'elements', or 'blocks'"
                )
    elif isinstance(payload.get("elements"), list):
        top_kf = (
            _resolve_page_keyframe(
                0,
                payload,
                keyframes=keyframes,
                by_frame_id=by_frame_id,
                issues=issues,
            )
            if payload.get("frame_id") is not None
            else (keyframes[0] if keyframes else None)
        )
        blocks = _normalize_paddle_page(
            payload["elements"],
            page=payload,
            payload=payload,
            bound_kf=top_kf,
            keyframes=keyframes,
            by_frame_id=by_frame_id,
            batch_id=batch_id,
            encoded_frame_sizes=encoded_frame_sizes,
            issues=issues,
            page_label="Page 0",
        )
    else:
        issues.append(
            "Sidecar JSON has no 'blocks', 'pages', 'content_list', or 'elements' array"
        )

    timestamps = [record.timestamp_sec for record in keyframes]
    frame_ids = [record.frame_id for record in keyframes]
    usage = payload.get("usage")
    prompt_tokens = 0
    completion_tokens = 0
    cost_usd = 0.0
    if isinstance(usage, Mapping):
        try:
            prompt_tokens = max(0, int(usage.get("prompt_tokens") or 0))
        except (TypeError, ValueError):
            prompt_tokens = 0
        try:
            completion_tokens = max(0, int(usage.get("completion_tokens") or 0))
        except (TypeError, ValueError):
            completion_tokens = 0
        try:
            cost_usd = max(0.0, float(usage.get("cost_usd") or 0.0))
        except (TypeError, ValueError):
            cost_usd = 0.0

    resolved_model = str(payload.get("model") or model_name or "").strip()
    return BatchRecognitionResult(
        batch_id=batch_id,
        batch_index=batch_index,
        frame_ids=frame_ids,
        timestamp_start=min(timestamps, default=0.0),
        timestamp_end=max(timestamps, default=0.0),
        blocks=blocks,
        model_name=resolved_model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_usd=cost_usd,
        raw_response_excerpt=json.dumps(payload, ensure_ascii=False)[:2000],
        warnings=issues,
    )


class SidecarRecognizer:
    """Async pure-offline OCR / layout HTTP sidecar implementing ``RecognizerBackend``."""

    def __init__(
        self,
        config: RecognitionConfig,
        *,
        transport: Any | None = None,
        privacy_gateway: PrivacyGateway | None = None,
        privacy_authorization: AuthorizationRecord | None = None,
        privacy_context: PrivacyContext | None = None,
        privacy_validator: PrivacyValidator | None = None,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        sanitized_artifacts: Mapping[str, PreparedFrameArtifact | bytes] | None = None,
        cancel_token: Any | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._client: Any | None = None
        self.privacy_gateway = privacy_gateway
        self.privacy_authorization = privacy_authorization
        self.privacy_context = privacy_context
        self.privacy_validator = privacy_validator
        self.source_classification = source_classification
        self.sanitized_artifacts: dict[str, PreparedFrameArtifact | bytes] = dict(
            sanitized_artifacts or {}
        )
        self.cancel_token = cancel_token
        self._privacy_enabled = bool(
            privacy_gateway is not None
            or (privacy_context is not None and privacy_context.enabled)
        )

    @property
    def model_name(self) -> str:
        return self.config.model

    def _endpoint(self) -> str:
        root = normalize_sidecar_root_url(self.config.base_url)
        if not root:
            raise VLMResponseError("Recognition base_url is not configured")
        return f"{root}/v1/recognize-batch"

    def _ensure_api_key(self) -> str:
        api_key = (self.config.api_key or "").strip()
        if api_key:
            return api_key
        if is_local_endpoint(self.config.base_url):
            return ""
        raise VLMResponseError(
            "Recognition API key is not configured; set VIDEO_SCRIBE_VLM_API_KEY "
            "or recognition.api_key"
        )

    def _get_client(self) -> Any:
        if self._client is None:
            if not self._privacy_enabled:
                self._ensure_api_key()
            self._client = create_passthrough_async_client(
                timeout=self.config.request_timeout_sec,
                headers=build_auth_headers(self.config),
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        """Close the pooled async HTTP client cleanly."""
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def __aenter__(self) -> SidecarRecognizer:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    def _prepare_private_frame(
        self, record: KeyframeRecord
    ) -> tuple[str, int, int, str]:
        """Return base64 + dimensions from the frozen Z1 bytes (never re-encode Z0)."""
        artifact = self.sanitized_artifacts.get(record.frame_id)
        if artifact is None:
            raise PrivacyPolicyError(
                "Privacy mode requires frozen sanitized frame bytes before recognition",
                reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
                decision=PrivacyDecision.BLOCK,
            )
        frozen = (
            artifact.frozen_bytes
            if isinstance(artifact, PreparedFrameArtifact)
            else bytes(artifact)
        )
        if not frozen:
            raise PrivacyPolicyError(
                "Frozen sanitized frame bytes are empty",
                reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
                decision=PrivacyDecision.BLOCK,
            )
        data_uri = frozen_bytes_to_data_uri(frozen)
        header, _, encoded = data_uri.partition(",")
        mime_type = header[len("data:") :].split(";", 1)[0] or "image/png"
        with Image.open(BytesIO(frozen)) as image:
            width, height = image.size
        return encoded, width, height, mime_type

    def _build_request_payload(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None,
    ) -> tuple[dict[str, Any], dict[str, tuple[int, int]]]:
        frames: list[dict[str, Any]] = []
        encoded_sizes: dict[str, tuple[int, int]] = {}
        for record in keyframes:
            if self._privacy_enabled:
                b64_png, enc_w, enc_h, mime_type = self._prepare_private_frame(record)
            else:
                b64_png, enc_w, enc_h = _prepare_image_payload(
                    Path(record.image_path), self.config
                )
                mime_type = "image/png"
            encoded_sizes[record.frame_id] = (enc_w, enc_h)
            frames.append(
                {
                    "frame_id": record.frame_id,
                    "seq_index": record.seq_index,
                    "timestamp_sec": record.timestamp_sec,
                    "width": enc_w,
                    "height": enc_h,
                    "source_width": record.width,
                    "source_height": record.height,
                    "mime_type": mime_type,
                    "image_base64": b64_png,
                }
            )
        payload: dict[str, Any] = {
            "schema": SIDECAR_REQUEST_SCHEMA,
            "batch_id": batch_id,
            "batch_index": batch_index,
            "model": self.config.model,
            "frames": frames,
        }
        if anchor is not None:
            payload["anchor"] = anchor.model_dump(mode="json")
        return payload, encoded_sizes

    async def _post_recognize(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._privacy_enabled:
            return await self._post_recognize_privacy(payload)
        client = self._get_client()
        endpoint = self._endpoint()
        attempts = max(1, self.config.max_retries + 1)
        retryer = AsyncRetrying(
            stop=stop_after_attempt(attempts),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=8.0),
            retry=retry_if_exception(
                lambda exc: isinstance(exc, _RetryableSidecarError)
                or _is_retryable_exception(exc)
            ),
            reraise=True,
        )
        try:
            async for attempt in retryer:
                with attempt:
                    response = await client.post(endpoint, json=payload)
                    return self._parse_recognize_response(response)
        except PrivacyError:
            raise
        except Exception as exc:
            msg = _sanitize_error_text(
                f"Sidecar request failed ({exc.__class__.__name__}): {exc}",
                self.config.api_key,
            )
            raise VLMResponseError(msg) from exc
        raise VLMResponseError("Sidecar request failed without a response")  # pragma: no cover

    def _parse_recognize_response(self, response: Any) -> dict[str, Any]:
        status = response.status_code
        if status == 429 or status >= 500:
            snippet = _sanitize_error_text(
                response.text[:400].replace("\n", " "), self.config.api_key
            )
            raise _RetryableSidecarError(
                f"HTTP {status} from sidecar endpoint: {snippet}"
            )
        if status >= 400:
            snippet = _sanitize_error_text(
                response.text[:400].replace("\n", " "), self.config.api_key
            )
            raise VLMResponseError(f"HTTP {status} from sidecar endpoint: {snippet}")
        try:
            parsed = response.json()
        except ValueError as exc:
            raise VLMResponseError("Sidecar endpoint returned non-JSON body") from exc
        if not isinstance(parsed, dict):
            raise VLMResponseError("Sidecar endpoint returned a non-object JSON body")
        return parsed

    async def _post_recognize_privacy(self, payload: dict[str, Any]) -> dict[str, Any]:
        gateway = self.privacy_gateway
        if gateway is None:
            raise PrivacyPolicyError(
                "Privacy mode requires a PrivacyGateway for sidecar recognition",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                decision=PrivacyDecision.BLOCK,
            )
        endpoint = self._endpoint()
        _url, _destination = gateway.policy_engine.normalize_and_check_destination(
            endpoint,
            model_id=self.config.model,
            purpose=RequestPurpose.RECOGNIZE_BATCH,
        )

        api_key = (self.config.api_key or "").strip()
        job_id = (
            self.privacy_authorization.job_id
            if self.privacy_authorization is not None
            else ""
        )
        outbound = prepare_privacy_payload(
            gateway=gateway,
            url=endpoint,
            model_id=self.config.model,
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            body_bytes=canonical_json_bytes(payload),
            content_type="application/json",
            api_key=api_key,
            job_id=job_id,
        )
        response = await dispatch_privacy_async(
            gateway=gateway,
            validator=self.privacy_validator,
            payload=outbound,
            authorization=self.privacy_authorization,
            source_classification=self.source_classification,
            cancel_token=self.cancel_token,
        )
        return self._privacy_response_object(response)

    def _privacy_response_object(self, response: Any) -> dict[str, Any]:
        status = response.status_code
        if status >= 400:
            snippet = _sanitize_error_text(
                response.text[:400].replace("\n", " "), self.config.api_key
            )
            raise VLMResponseError(f"HTTP {status} from sidecar endpoint: {snippet}")
        try:
            parsed = response.json()
        except ValueError as exc:
            raise VLMResponseError("Sidecar endpoint returned non-JSON body") from exc
        if not isinstance(parsed, dict):
            raise VLMResponseError("Sidecar endpoint returned a non-object JSON body")
        return parsed

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        if not self._privacy_enabled:
            self._ensure_api_key()
        if not keyframes:
            return BatchRecognitionResult(
                batch_id=batch_id,
                batch_index=batch_index,
                model_name=self.config.model,
                warnings=["No keyframes in batch; nothing to recognize"],
            )

        request_payload, encoded_sizes = self._build_request_payload(
            batch_id, batch_index, keyframes, anchor
        )
        response_payload = await self._post_recognize(request_payload)
        result = normalize_sidecar_response(
            response_payload,
            keyframes=keyframes,
            batch_id=batch_id,
            batch_index=batch_index,
            model_name=self.config.model,
            encoded_frame_sizes=encoded_sizes,
        )
        if is_local_endpoint(self.config.base_url):
            result = result.model_copy(update={"cost_usd": 0.0})
        if result.raw_response_excerpt:
            result = result.model_copy(
                update={
                    "raw_response_excerpt": _sanitize_error_text(
                        result.raw_response_excerpt, self.config.api_key
                    )
                }
            )
        return result


def _sidecar_hint(config: RecognitionConfig, *, is_local: bool) -> str:
    if is_local:
        return (
            "Start the local OCR/layout sidecar (for example on http://127.0.0.1:8100) "
            "and verify it exposes GET /health or GET /v1/models."
        )
    return (
        "Check recognition.base_url, that the sidecar exposes /health or /v1/models, "
        "and that recognition.api_key / VIDEO_SCRIBE_VLM_API_KEY is valid."
    )


def _extract_models_from_payload(payload: Any) -> list[str]:
    models: list[str] = []
    if not isinstance(payload, Mapping):
        return models
    for entry in payload.get("data") or []:
        if isinstance(entry, Mapping) and isinstance(entry.get("id"), str):
            models.append(entry["id"])
    for entry in payload.get("models") or []:
        if isinstance(entry, str) and entry.strip():
            models.append(entry.strip())
        elif isinstance(entry, Mapping):
            name = entry.get("name") or entry.get("id")
            if isinstance(name, str) and name.strip():
                models.append(name.strip())
    single_model = payload.get("model")
    if isinstance(single_model, str):
        cleaned_single = single_model.strip()
        if cleaned_single and cleaned_single not in models:
            models.append(cleaned_single)
    return models


def check_sidecar_endpoint(
    config: RecognitionConfig,
    *,
    timeout_sec: float = 10.0,
    transport: Any | None = None,
    privacy_config: PrivacyConfig | None = None,
    privacy_gateway: PrivacyGateway | None = None,
) -> VLMHealthCheck:
    """Probe a sidecar via ``GET /health`` (falling back to ``/v1/models`` only on 404)."""
    is_local = is_local_endpoint(config.base_url)
    root_url = normalize_sidecar_root_url(config.base_url)
    if not recognition_is_configured(config) or not root_url:
        return VLMHealthCheck(
            provider=config.provider,
            base_url=config.base_url,
            model=config.model,
            is_local=is_local,
            configured=False,
            reachable=False,
            model_found=None,
            available_models=[],
            latency_ms=None,
            error="Endpoint is not configured",
            hint=(
                "Set recognition.api_key (or VIDEO_SCRIBE_VLM_API_KEY) or use a "
                "loopback base_url such as http://127.0.0.1:8100."
            ),
        )
    privacy_on = bool(
        privacy_gateway is not None
        or (privacy_config is not None and privacy_config.enabled)
    )
    if privacy_on and privacy_gateway is None:
        return VLMHealthCheck(
            provider=config.provider,
            base_url=config.base_url,
            model=config.model,
            is_local=is_local,
            configured=True,
            reachable=False,
            model_found=None,
            available_models=[],
            latency_ms=None,
            error="PRIVACY_GATEWAY_REQUIRED",
            hint="Privacy mode requires a PrivacyGateway for endpoint probing.",
        )

    started = time.perf_counter()
    try:
        if privacy_on:
            health_resp = privacy_gateway.probe(
                f"{root_url}/health",
                model_id=config.model,
                purpose=RequestPurpose.ENDPOINT_PROBE,
                timeout=timeout_sec,
            )
            if health_resp.status_code != 404:
                latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                return _interpret_health_response(
                    health_resp,
                    config=config,
                    is_local=is_local,
                    latency_ms=latency_ms,
                )
            models_resp = privacy_gateway.probe(
                f"{root_url}/v1/models",
                model_id=config.model,
                purpose=RequestPurpose.ENDPOINT_PROBE,
                timeout=timeout_sec,
            )
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            return _interpret_models_fallback_response(
                models_resp,
                config=config,
                is_local=is_local,
                latency_ms=latency_ms,
            )
        with create_passthrough_sync_client(
            timeout=timeout_sec,
            headers=build_auth_headers(config),
            transport=transport,
        ) as client:
            health_resp = client.get(f"{root_url}/health")
            if health_resp.status_code != 404:
                latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                return _interpret_health_response(
                    health_resp,
                    config=config,
                    is_local=is_local,
                    latency_ms=latency_ms,
                )

            models_resp = client.get(f"{root_url}/v1/models")
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            return _interpret_models_fallback_response(
                models_resp,
                config=config,
                is_local=is_local,
                latency_ms=latency_ms,
            )
    except PrivacyError as exc:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return VLMHealthCheck(
            provider=config.provider,
            base_url=config.base_url,
            model=config.model,
            is_local=is_local,
            configured=True,
            reachable=False,
            model_found=None,
            available_models=[],
            latency_ms=latency_ms,
            error=_privacy_offline_error(exc),
            hint="Privacy Shield blocked the endpoint probe before any request.",
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        err = _sanitize_error_text(f"Request failed: {type(exc).__name__}", config.api_key)
        return VLMHealthCheck(
            provider=config.provider,
            base_url=config.base_url,
            model=config.model,
            is_local=is_local,
            configured=True,
            reachable=False,
            model_found=None,
            available_models=[],
            latency_ms=latency_ms,
            error=err,
            hint=_sidecar_hint(config, is_local=is_local),
        )


def _classify_http_status(
    status: int,
    *,
    base_result: dict[str, Any],
    config: RecognitionConfig,
    is_local: bool,
    not_found_error: str | None = None,
) -> VLMHealthCheck | None:
    if status in {401, 403}:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error=f"Authentication failed (HTTP {status})",
            hint="Check recognition.api_key / VIDEO_SCRIBE_VLM_API_KEY.",
        )
    if status == 404 and not_found_error is not None:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error=not_found_error,
            hint=_sidecar_hint(config, is_local=is_local),
        )
    if status >= 500:
        return VLMHealthCheck(
            **base_result,
            reachable=False,
            model_found=None,
            available_models=[],
            error=f"Server error (HTTP {status})",
            hint=_sidecar_hint(config, is_local=is_local),
        )
    if status >= 400:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error=f"Request rejected (HTTP {status})",
            hint=_sidecar_hint(config, is_local=is_local),
        )
    if status != 200:
        return VLMHealthCheck(
            **base_result,
            reachable=False,
            model_found=None,
            available_models=[],
            error=f"Unexpected HTTP {status}",
            hint=_sidecar_hint(config, is_local=is_local),
        )
    return None


def _interpret_health_response(
    response: Any,
    *,
    config: RecognitionConfig,
    is_local: bool,
    latency_ms: float,
) -> VLMHealthCheck:
    base_result = {
        "provider": config.provider,
        "base_url": config.base_url,
        "model": config.model,
        "is_local": is_local,
        "configured": True,
        "latency_ms": latency_ms,
    }
    status_failure = _classify_http_status(
        response.status_code,
        base_result=base_result,
        config=config,
        is_local=is_local,
    )
    if status_failure is not None:
        return status_failure

    payload: Any = None
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, Mapping) and "status" in payload:
        raw_status = payload.get("status")
        norm_status = str(raw_status or "").strip().lower()
        if norm_status not in _HEALTHY_STATUSES:
            err = _sanitize_error_text(
                f"Sidecar reported unhealthy status: {raw_status!r}",
                config.api_key,
            )
            return VLMHealthCheck(
                **base_result,
                reachable=False,
                model_found=None,
                available_models=[],
                error=err,
                hint=_sidecar_hint(config, is_local=is_local),
            )

    models = _extract_models_from_payload(payload)
    model_found: bool | None = None
    if models:
        model_found = True if _model_is_available(config.model, models) else None
    return VLMHealthCheck(
        **base_result,
        reachable=True,
        model_found=model_found,
        available_models=models[:50],
        error=None,
        hint=None,
    )


def _interpret_models_fallback_response(
    response: Any,
    *,
    config: RecognitionConfig,
    is_local: bool,
    latency_ms: float,
) -> VLMHealthCheck:
    base_result = {
        "provider": config.provider,
        "base_url": config.base_url,
        "model": config.model,
        "is_local": is_local,
        "configured": True,
        "latency_ms": latency_ms,
    }
    status_failure = _classify_http_status(
        response.status_code,
        base_result=base_result,
        config=config,
        is_local=is_local,
        not_found_error="Sidecar health/models endpoints not found (HTTP 404)",
    )
    if status_failure is not None:
        return status_failure

    try:
        payload = response.json()
    except ValueError:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error="Models response was not valid JSON",
            hint=_sidecar_hint(config, is_local=is_local),
        )

    models = _extract_models_from_payload(payload)
    if not models:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error="Endpoint returned no models",
            hint=_sidecar_hint(config, is_local=is_local),
        )

    model_found = _model_is_available(config.model, models)
    hint = None if model_found else _sidecar_hint(config, is_local=is_local)
    return VLMHealthCheck(
        **base_result,
        reachable=True,
        model_found=model_found,
        available_models=models[:50],
        error=None,
        hint=hint,
    )
