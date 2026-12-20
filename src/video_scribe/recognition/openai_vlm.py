"""OpenAI-compatible async Vision backend and synchronous boundary arbiter."""

from __future__ import annotations

import base64
import ipaddress
import json
import math
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image
from tenacity import (
    AsyncRetrying,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from video_scribe.cancellation import CancelToken, JobCancelledError, raise_if_cancelled
from video_scribe.config import (
    PrivacyConfig,
    RecognitionConfig,
    tighten_with_org_policy,
)
from video_scribe.ingest.enhance import enhance_pil_image
from video_scribe.privacy.gateway import (
    PrivacyGateway,
    create_passthrough_async_client,
    create_passthrough_sync_client,
)
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PreparedFrameArtifact,
    PrivacyContext,
    PrivacyDecision,
    PrivacyError,
    PrivacyPolicyError,
)
from video_scribe.privacy.validator import PrivacyValidator, require_allow
from video_scribe.recognition.prompts import SYSTEM_PROMPT, build_user_prompt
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
    PrivacyMode,
    ProcessingProfile,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    StructuredTaskResult,
    TaskKind,
    derive_payload_profile,
)
from video_scribe.schemas.video import KeyframeRecord

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)
_JSON_FENCED_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^\s*```[^\n]*\n?(.*?)\n?```\s*$", re.DOTALL)
_TABLE_SEPARATOR_RE = re.compile(r"^:?-{2,}:?$")

_TYPE_ALIASES: dict[str, BlockType] = {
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

_FIGURE_TYPES: dict[str, FigureType] = {member.value: member for member in FigureType}


class VLMResponseError(RuntimeError):
    """Raised when the vision endpoint returns an unusable response."""


class _RetryableVLMError(VLMResponseError):
    """Internal marker for HTTP 429/5xx responses that tenacity should retry."""


def _is_retryable_exception(exc: BaseException) -> bool:
    """Retry transport-level failures only; never privacy or protocol errors."""
    if isinstance(exc, _RetryableVLMError):
        return True
    return not isinstance(
        exc, (VLMResponseError, JobCancelledError, PrivacyError)
    )


def is_local_endpoint(base_url: str) -> bool:
    """True only for loopback HTTP(S) endpoints without embedded credentials."""
    try:
        parsed = urlparse((base_url or "").strip())
        scheme = parsed.scheme.lower()
        host = parsed.hostname
    except ValueError:
        return False
    if scheme not in {"http", "https"}:
        return False
    if not host:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = host.strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def recognition_is_configured(config: RecognitionConfig) -> bool:
    """A backend is usable with an API key or a trusted loopback endpoint."""
    return bool((config.api_key or "").strip()) or is_local_endpoint(config.base_url)


def build_auth_headers(config: RecognitionConfig) -> dict[str, str]:
    """Build request headers, never emitting an empty ``Authorization`` header."""
    headers = {"Content-Type": "application/json"}
    api_key = (config.api_key or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _redact_secret(text: str, secret: str) -> str:
    """Scrub a configured API key from diagnostic snippets and error strings."""
    token = (secret or "").strip()
    if not token:
        return text
    return text.replace(token, "[REDACTED]")


def _encode_pil_to_data_uri(image: Image.Image, max_long_edge: int) -> str:
    """Resize and JPEG-encode an in-memory image without touching the source file."""
    width, height = image.size
    longest = max(width, height)
    if longest > max_long_edge:
        scale = max_long_edge / float(longest)
        resized = (
            max(1, int(round(width * scale))),
            max(1, int(round(height * scale))),
        )
        image = image.resize(resized, Image.Resampling.LANCZOS)
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=85, optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def encode_image_data_uri(image_path: Path, config: RecognitionConfig) -> str:
    """Enhance (in memory) and JPEG-encode a keyframe for VLM requests."""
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
    return _encode_pil_to_data_uri(image, config.max_image_long_edge)


def _next_non_ws_index(text: str, start: int) -> int | None:
    idx = start
    length = len(text)
    while idx < length and text[idx] in " \t\r\n":
        idx += 1
    return idx if idx < length else None


def _is_valid_string_closer(
    snippet: str,
    quote_index: int,
    *,
    is_key: bool,
    container_stack: list[str],
) -> bool:
    """Return True when ``snippet[quote_index]`` can legally close a JSON string."""
    nxt_idx = _next_non_ws_index(snippet, quote_index + 1)
    if nxt_idx is None:
        return True
    nxt = snippet[nxt_idx]
    if is_key:
        return nxt == ":"

    if nxt not in ",}]":
        return False

    container = container_stack[-1] if container_stack else ""
    if nxt == ",":
        after_idx = _next_non_ws_index(snippet, nxt_idx + 1)
        if after_idx is None:
            return True
        after = snippet[after_idx]
        if container == "{":
            # In a JSON object, a comma after a string value must be followed by
            # the next quoted key or a trailing '}'.
            return after in '"}'
        if container == "[":
            return after in '"{[-0123456789tfn]'
        return True

    if nxt == "}":
        if container != "{":
            return False
        if len(container_stack) == 1:
            return True
        after_idx = _next_non_ws_index(snippet, nxt_idx + 1)
        if after_idx is None:
            return True
        after = snippet[after_idx]
        if after not in ",}]":
            return False
        if after == ",":
            parent = container_stack[-2] if len(container_stack) >= 2 else ""
            after_comma_idx = _next_non_ws_index(snippet, after_idx + 1)
            if after_comma_idx is not None:
                after_comma = snippet[after_comma_idx]
                if parent == "[" and after_comma == "{":
                    inside_idx = _next_non_ws_index(snippet, after_comma_idx + 1)
                    if inside_idx is not None and snippet[inside_idx] not in '"}':
                        return False
                elif parent == "{" and after_comma not in '"}':
                    return False
        return True

    # nxt == "]"
    if container == "[":
        if len(container_stack) == 1:
            return True
        after_idx = _next_non_ws_index(snippet, nxt_idx + 1)
        if after_idx is None:
            return True
        return snippet[after_idx] in ",}]"
    # Tolerate swapped/missing '}' right before an outer ']' at the end of a block
    # (e.g. `{"blocks": [{"text": "..."]}]` emitted by small local VLMs).
    if container == "{" and "[" in container_stack:
        after_idx = _next_non_ws_index(snippet, nxt_idx + 1)
        if after_idx is None or snippet[after_idx] in "}]":
            return True
    return False


def repair_json_text(snippet: str) -> str:
    """Repair common LLM JSON defects in a single string-aware pass."""
    output: list[str] = []
    index = 0
    in_string = False
    string_is_key = False
    container_stack: list[str] = []
    prev_non_ws = ""
    length = len(snippet)
    while index < length:
        char = snippet[index]
        if in_string:
            if char == "\\":
                if index + 1 >= length:
                    output.append("\\\\")
                    index += 1
                    continue
                nxt = snippet[index + 1]
                if nxt in '"\\/bfnrt':
                    output.append(char)
                    output.append(nxt)
                    index += 2
                    continue
                if nxt == "u":
                    hex_digits = snippet[index + 2 : index + 6]
                    if len(hex_digits) == 4 and all(
                        digit in "0123456789abcdefABCDEF" for digit in hex_digits
                    ):
                        output.append(snippet[index : index + 6])
                        index += 6
                        continue
                    output.append("\\\\")
                    index += 1
                    continue
                output.append("\\\\")
                index += 1
                continue
            if char == '"':
                if _is_valid_string_closer(
                    snippet,
                    index,
                    is_key=string_is_key,
                    container_stack=container_stack,
                ):
                    output.append(char)
                    in_string = False
                    string_is_key = False
                    prev_non_ws = '"'
                else:
                    output.append('\\"')
                index += 1
                continue
            if char == "\n":
                output.append("\\n")
                index += 1
                continue
            if char == "\r":
                output.append("\\r")
                index += 1
                continue
            if char == "\t":
                output.append("\\t")
                index += 1
                continue
            output.append(char)
            index += 1
            continue
        if char == '"':
            in_string = True
            string_is_key = (
                bool(container_stack)
                and container_stack[-1] == "{"
                and prev_non_ws in ("{", ",")
            )
            output.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < length and snippet[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead < length and snippet[lookahead] in "}]":
                index += 1
                continue
            prev_non_ws = ","
            output.append(char)
            index += 1
            continue
        if char in "{[":
            container_stack.append(char)
            prev_non_ws = char
        elif char in "}]":
            expected_open = "{" if char == "}" else "["
            if container_stack and container_stack[-1] == expected_open:
                container_stack.pop()
            elif expected_open in container_stack:
                # Auto-close mismatched inner container(s) before emitting this closer.
                while container_stack and container_stack[-1] != expected_open:
                    missing = container_stack.pop()
                    output.append("}" if missing == "{" else "]")
                if container_stack and container_stack[-1] == expected_open:
                    container_stack.pop()
            prev_non_ws = char
        elif char not in " \t\r\n":
            prev_non_ws = char
        output.append(char)
        index += 1
    if in_string:
        output.append('"')
    elif container_stack == ["{"]:
        # Only auto-close a missing final root '}' after the inner arrays/objects
        # already closed cleanly; mid-string or mid-block truncation must still fail
        # parsing so recognize_batch triggers a retry instead of silently dropping text.
        output.append("}")
    return "".join(output)


def _strip_think_blocks(text: str, *, allow_list: bool) -> str:
    cleaned = re.sub(
        r"<think\b[^>]*>.*?</think\s*>",
        "",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    unclosed = re.search(r"<think\b", cleaned, re.IGNORECASE)
    if unclosed is None:
        return cleaned
    starts = [cleaned.find("{", unclosed.end())]
    if allow_list:
        starts.append(cleaned.find("[", unclosed.end()))
    found = [position for position in starts if position >= 0]
    if not found:
        return cleaned
    return cleaned[min(found) :]


def _decode_json_object(content: str, *, allow_list: bool = True) -> dict[str, Any]:
    """Extract a JSON object from noisy model output, repairing common defects.

    A strict parse of the whole payload runs first so legitimate JSON that
    contains ``<think>`` text inside a string is never rewritten.
    """
    text = (content or "").strip()
    if not text:
        raise VLMResponseError("Model response did not contain a valid JSON object")

    def accept(value: Any) -> dict[str, Any] | None:
        if isinstance(value, dict):
            return value
        if allow_list and isinstance(value, list):
            return {"blocks": value}
        return None

    try:
        direct = accept(json.loads(text))
    except json.JSONDecodeError:
        direct = None
    if direct is not None:
        return direct

    cleaned = _strip_think_blocks(text, allow_list=allow_list)
    candidates: list[str] = [
        match.group(1).strip() for match in _JSON_FENCED_BLOCK_RE.finditer(cleaned)
    ]
    fence = _JSON_FENCE_RE.match(cleaned)
    if fence:
        candidates.append(fence.group(1).strip())
    candidates.append(cleaned)

    decoder = json.JSONDecoder()
    for raw_candidate in candidates:
        candidate = _strip_think_blocks(raw_candidate, allow_list=allow_list).strip()
        if not candidate:
            continue
        if not allow_list and candidate.lstrip().startswith("["):
            continue
        try:
            parsed = accept(json.loads(candidate))
        except json.JSONDecodeError:
            parsed = None
        if parsed is not None:
            return parsed

        starts: list[int] = []
        position = candidate.find("{")
        while position != -1:
            starts.append(position)
            position = candidate.find("{", position + 1)
        if allow_list:
            position = candidate.find("[")
            while position != -1:
                starts.append(position)
                position = candidate.find("[", position + 1)
        for start in sorted(starts)[:16]:
            suffix = candidate[start:]
            try:
                parsed, _end = decoder.raw_decode(suffix)
            except json.JSONDecodeError:
                try:
                    parsed, _end = decoder.raw_decode(repair_json_text(suffix))
                except json.JSONDecodeError:
                    continue
            accepted = accept(parsed)
            if accepted is not None:
                return accepted
    raise VLMResponseError("Model response did not contain a valid JSON object")


def _stringify_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        return " ".join(_stringify_cell(item) for item in value).strip()
    return str(value).strip()


def _coerce_bbox(raw: Any) -> NormBBox | None:
    if isinstance(raw, dict):
        try:
            return NormBBox.from_raw(
                float(raw.get("x1", 0.0)),
                float(raw.get("y1", 0.0)),
                float(raw.get("x2", 0.0)),
                float(raw.get("y2", 0.0)),
            )
        except (TypeError, ValueError):
            return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return NormBBox.from_raw(*(float(item) for item in raw))
        except (TypeError, ValueError):
            return None
    return None


def _strip_code_fence(text: str) -> str:
    match = _CODE_FENCE_RE.match(text)
    return match.group(1) if match else text


def _strip_math_delimiters(text: str) -> str:
    stripped = text.strip()
    if len(stripped) >= 4 and stripped.startswith("$$") and stripped.endswith("$$"):
        return stripped[2:-2].strip()
    if len(stripped) >= 2 and stripped.startswith("$") and stripped.endswith("$"):
        return stripped[1:-1].strip()
    return stripped


def _parse_gfm_table(text: str) -> tuple[list[str], list[list[str]]]:
    rows: list[list[str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        cells = [_stringify_cell(cell) for cell in line.strip("|").split("|")]
        if cells and all(_TABLE_SEPARATOR_RE.match(cell) for cell in cells):
            continue
        rows.append(cells)
    if not rows:
        return [], []
    return rows[0], rows[1:]


def parse_blocks_payload(
    payload: dict[str, Any] | list[Any],
    *,
    keyframes: Sequence[KeyframeRecord] = (),
    batch_id: str = "",
    warnings: list[str] | None = None,
) -> list[DocumentBlock]:
    """Map raw VLM JSON into validated ``DocumentBlock`` IR with clamped bboxes."""
    issues = warnings if warnings is not None else []
    raw_blocks: Any
    if isinstance(payload, list):
        raw_blocks = payload
    else:
        raw_blocks = payload.get("blocks")
        if raw_blocks is None and isinstance(payload.get("document"), dict):
            raw_blocks = payload["document"].get("blocks")
    if not isinstance(raw_blocks, list):
        issues.append("Response JSON has no 'blocks' array")
        return []

    frame_ids = [record.frame_id for record in keyframes]
    timestamp_start = min((record.timestamp_sec for record in keyframes), default=0.0)
    timestamp_end = max((record.timestamp_sec for record in keyframes), default=0.0)
    by_frame_id = {record.frame_id: record for record in keyframes}

    blocks: list[DocumentBlock] = []
    for position, raw in enumerate(raw_blocks):
        if not isinstance(raw, dict):
            issues.append(f"Block {position}: not a JSON object, skipped")
            continue
        type_key = str(raw.get("type") or raw.get("block_type") or "").strip().lower()
        block_type = _TYPE_ALIASES.get(type_key)
        if block_type is None:
            issues.append(f"Block {position}: unknown type {type_key!r}, skipped")
            continue

        text_value = raw.get("text", raw.get("content", ""))
        if isinstance(text_value, list):
            text = "\n".join(_stringify_cell(item) for item in text_value)
        else:
            text = "" if text_value is None else str(text_value)

        heading_level: int | None = None
        heading_numbering: str | None = None
        code_language: str | None = None
        table_headers: list[str] = []
        table_rows: list[list[str]] = []
        figure_type: FigureType | None = None
        figure_bbox: NormBBox | None = None
        figure_frame_id: str | None = None
        mermaid_code: str | None = None

        if block_type == BlockType.HEADING:
            text = text.strip()
            if type_key in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                heading_level = int(type_key[1])
            else:
                raw_level = raw.get("heading_level", raw.get("level", 2))
                try:
                    heading_level = max(1, min(6, int(raw_level)))
                except (TypeError, ValueError):
                    heading_level = 2
            raw_numbering = raw.get("numbering", raw.get("heading_numbering"))
            heading_numbering = str(raw_numbering).strip() if raw_numbering else None
        elif block_type == BlockType.CODE:
            text = _strip_code_fence(text)
            language = raw.get("language", raw.get("code_language"))
            code_language = str(language).strip().lower() if language else None
        elif block_type == BlockType.EQUATION:
            raw_latex = raw.get("latex")
            latex_text = "" if raw_latex is None else str(raw_latex)
            text = _strip_math_delimiters(text or latex_text)
        elif block_type == BlockType.TABLE:
            headers_raw = raw.get("headers", raw.get("table_headers"))
            rows_raw = raw.get("rows", raw.get("table_rows"))
            if isinstance(headers_raw, list):
                table_headers = [_stringify_cell(cell) for cell in headers_raw]
            if isinstance(rows_raw, list):
                table_rows = [
                    [_stringify_cell(cell) for cell in row]
                    for row in rows_raw
                    if isinstance(row, (list, tuple))
                ]
            if not table_headers and not table_rows and text.strip():
                table_headers, table_rows = _parse_gfm_table(text)
            text = text.strip()
        elif block_type == BlockType.FIGURE:
            description = raw.get("description")
            if description and not text.strip():
                text = str(description)
            text = text.strip()
            raw_figure_type = str(raw.get("figure_type") or "other").strip().lower()
            figure_type = _FIGURE_TYPES.get(raw_figure_type, FigureType.OTHER)
            figure_bbox = _coerce_bbox(raw.get("bbox", raw.get("figure_bbox")))
            if figure_bbox is None:
                issues.append(f"Block {position}: figure bbox missing or degenerate")
            raw_frame_id = raw.get("frame_id")
            raw_frame_index = raw.get("frame_index", raw.get("frame"))
            if isinstance(raw_frame_id, str) and raw_frame_id in by_frame_id:
                figure_frame_id = raw_frame_id
            elif (
                isinstance(raw_frame_index, int)
                and not isinstance(raw_frame_index, bool)
                and 0 <= raw_frame_index < len(keyframes)
            ):
                figure_frame_id = keyframes[raw_frame_index].frame_id
            raw_mermaid = raw.get("mermaid_code")
            mermaid_code = str(raw_mermaid).strip() if raw_mermaid else None
        else:
            text = text.strip()

        if not text.strip() and block_type not in {BlockType.TABLE, BlockType.FIGURE}:
            issues.append(f"Block {position}: empty {block_type} text, skipped")
            continue
        if block_type == BlockType.TABLE and not table_headers and not table_rows:
            issues.append(f"Block {position}: table has no headers or rows, skipped")
            continue
        if block_type == BlockType.FIGURE and figure_bbox is None and not text.strip():
            continue

        provenance_frame_ids = frame_ids
        provenance_start = timestamp_start
        provenance_end = timestamp_end
        if figure_frame_id and figure_frame_id in by_frame_id:
            record = by_frame_id[figure_frame_id]
            provenance_frame_ids = [figure_frame_id]
            provenance_start = record.timestamp_sec
            provenance_end = record.timestamp_sec

        raw_confidence = raw.get("confidence")
        confidence: float | None
        if raw_confidence is None or isinstance(raw_confidence, bool):
            confidence = None
        else:
            try:
                parsed_conf = float(raw_confidence)
                confidence = (
                    min(1.0, max(0.0, parsed_conf))
                    if math.isfinite(parsed_conf)
                    else None
                )
            except (TypeError, ValueError):
                confidence = None

        try:
            block = DocumentBlock(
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
                redaction_uncertain=bool(raw.get("redaction_uncertain", False)),
                provenance=ProvenanceRef(
                    frame_ids=provenance_frame_ids,
                    timestamp_start=provenance_start,
                    timestamp_end=provenance_end,
                    batch_id=batch_id or None,
                ),
                confidence=confidence,
            )
        except Exception as exc:
            issues.append(
                f"Block {position}: validation failed ({exc.__class__.__name__}), skipped"
            )
            continue
        blocks.append(block)
    return blocks


def _extract_message_content(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise VLMResponseError("Vision response contained no choices")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise VLMResponseError("Vision response contained no message")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        joined = "".join(chunks).strip()
        if joined:
            return joined
    raise VLMResponseError("Vision response message content was empty")


def _extract_usage(
    payload: dict[str, Any],
    *,
    input_price: float,
    output_price: float,
) -> tuple[int, int, float]:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, 0.0
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    cost = (prompt_tokens / 1_000_000.0) * input_price + (
        completion_tokens / 1_000_000.0
    ) * output_price
    return prompt_tokens, completion_tokens, round(cost, 6)


def _block_minimal(block: DocumentBlock) -> dict[str, Any]:
    data = block.model_dump(mode="json", exclude_none=True)
    for key in ("block_id", "figure_asset_path", "provenance"):
        data.pop(key, None)
    return data


_PRIVACY_JSON_CONTENT_TYPE = "application/json"


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize outbound JSON exactly once so validation and dispatch agree byte-for-byte."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def privacy_source_classification(
    authorization: AuthorizationRecord | None,
    fallback: SourceClassification = SourceClassification.UNKNOWN,
) -> SourceClassification:
    if authorization is not None:
        return authorization.source_classification
    return fallback


def prepare_privacy_payload(
    *,
    gateway: PrivacyGateway,
    url: str,
    model_id: str,
    purpose: RequestPurpose,
    body_bytes: bytes,
    content_type: str,
    api_key: str = "",
    job_id: str = "",
) -> ImmutableOutboundPayload:
    """Resolve an approved destination and freeze the exact outbound payload."""
    policy = getattr(gateway, "policy_engine", None)
    if policy is None:
        raise PrivacyPolicyError(
            "privacy gateway is missing its policy engine",
            reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
        )
    normalized_url, destination = policy.normalize_and_check_destination(
        url, model_id=model_id, purpose=purpose
    )
    key = api_key.strip()
    if key:
        gateway.bind_credential(destination.destination_id, f"Bearer {key}")
    return ImmutableOutboundPayload(
        method="POST",
        normalized_url=normalized_url,
        destination_id=destination.destination_id,
        model_id=model_id,
        purpose=purpose,
        content_type=content_type,
        body_bytes=bytes(body_bytes),
        job_id=job_id,
    )


def _privacy_validator(
    gateway: PrivacyGateway, validator: PrivacyValidator | None
) -> PrivacyValidator:
    if validator is not None:
        return validator
    return PrivacyValidator(gateway.policy_engine, config=gateway.config)


def dispatch_privacy_sync(
    *,
    gateway: PrivacyGateway,
    validator: PrivacyValidator | None,
    payload: ImmutableOutboundPayload,
    authorization: AuthorizationRecord | None,
    source_classification: SourceClassification = SourceClassification.UNKNOWN,
    cancel_token: CancelToken | None = None,
    known_canaries: Sequence[str] = (),
    processing_profile: Any = None,
    payload_profile: Any = None,
    permitted_field_refs: Sequence[str] | None = None,
    task_budget: Any = None,
) -> Any:
    """Validate, sign, and dispatch one frozen sync payload (no unguarded retries)."""
    active_validator = _privacy_validator(gateway, validator)
    validation = active_validator.validate_candidate_request(
        payload,
        authorization=authorization,
        source_classification=privacy_source_classification(
            authorization, source_classification
        ),
        known_canaries=known_canaries,
        processing_profile=processing_profile,
        payload_profile=payload_profile,
        permitted_field_refs=permitted_field_refs,
    )
    require_allow(validation)
    approval = gateway.issue_approval(payload, validation, authorization)
    return gateway.dispatch_sync(
        payload,
        approval,
        cancel_token=cancel_token,
        task_budget=task_budget,
        permitted_field_refs=permitted_field_refs,
    )


async def dispatch_privacy_async(
    *,
    gateway: PrivacyGateway,
    validator: PrivacyValidator | None,
    payload: ImmutableOutboundPayload,
    authorization: AuthorizationRecord | None,
    source_classification: SourceClassification = SourceClassification.UNKNOWN,
    cancel_token: CancelToken | None = None,
    known_canaries: Sequence[str] = (),
) -> Any:
    """Async twin of :func:`dispatch_privacy_sync`."""
    active_validator = _privacy_validator(gateway, validator)
    validation = active_validator.validate_candidate_request(
        payload,
        authorization=authorization,
        source_classification=privacy_source_classification(
            authorization, source_classification
        ),
        known_canaries=known_canaries,
    )
    require_allow(validation)
    approval = gateway.issue_approval(payload, validation, authorization)
    return await gateway.dispatch_async(payload, approval, cancel_token=cancel_token)


def frozen_bytes_to_data_uri(frozen_bytes: bytes) -> str:
    """Encode Z1 frozen bytes without re-reading or re-encoding the Z0 source."""
    mime = "image/png"
    if frozen_bytes.startswith(b"\xff\xd8"):
        mime = "image/jpeg"
    elif frozen_bytes.startswith(b"GIF8"):
        mime = "image/gif"
    elif frozen_bytes[:4] == b"RIFF" and frozen_bytes[8:12] == b"WEBP":
        mime = "image/webp"
    return f"data:{mime};base64,{base64.b64encode(frozen_bytes).decode('ascii')}"


def _raise_privacy_gateway_required() -> None:
    raise PrivacyPolicyError(
        "Privacy Shield is enabled but no PrivacyGateway was supplied",
        reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
        decision=PrivacyDecision.BLOCK,
    )


def _privacy_response_status_error(response: Any, *, label: str) -> None:
    status = response.status_code
    if status >= 400:
        snippet = str(getattr(response, "text", ""))[:400].replace("\n", " ")
        raise VLMResponseError(f"HTTP {status} from {label} endpoint: {snippet}")


def _privacy_offline_error(exc: PrivacyError) -> str:
    codes = tuple(getattr(exc, "reason_codes", ()) or ())
    if ReasonCode.OFFLINE_MODE in codes:
        return "OFFLINE_MODE"
    if getattr(exc, "decision", None) == PrivacyDecision.LOCAL_ONLY:
        return "LOCAL_ONLY"
    return f"Privacy blocked: {type(exc).__name__}"


def _privacy_health_block(
    config: RecognitionConfig,
    *,
    timeout_error: str | None,
) -> VLMHealthCheck:
    is_local = is_local_endpoint(config.base_url)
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
        error=timeout_error,
        hint="Privacy Shield blocked the probe; check approved destinations and mode.",
    )


class OpenAIVLMRecognizer:
    """Async OpenAI-compatible ``/chat/completions`` vision backend."""

    def __init__(
        self,
        config: RecognitionConfig,
        *,
        transport: Any = None,
        price_input_per_mtok: float = 0.0,
        price_output_per_mtok: float = 0.0,
        privacy_gateway: PrivacyGateway | None = None,
        privacy_authorization: AuthorizationRecord | None = None,
        privacy_context: PrivacyContext | None = None,
        privacy_validator: PrivacyValidator | None = None,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        sanitized_artifacts: Mapping[str, PreparedFrameArtifact | bytes] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._client: Any = None
        self._input_price = price_input_per_mtok
        self._output_price = price_output_per_mtok
        self.privacy_gateway = privacy_gateway
        self.privacy_authorization = privacy_authorization
        self.privacy_context = privacy_context
        self.privacy_validator = privacy_validator
        self.source_classification = source_classification
        self.sanitized_artifacts = dict(sanitized_artifacts or {})
        self.cancel_token = cancel_token
        self._privacy_enabled = bool(
            privacy_gateway is not None
            or (privacy_context is not None and privacy_context.enabled)
        )

    @property
    def model_name(self) -> str:
        return self.config.model

    def _endpoint(self) -> str:
        base = (self.config.base_url or "").strip().rstrip("/")
        if not base:
            raise VLMResponseError("Recognition base_url is not configured")
        return f"{base}/chat/completions"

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
            self._ensure_api_key()
            self._client = create_passthrough_async_client(
                timeout=self.config.request_timeout_sec,
                headers=build_auth_headers(self.config),
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        """Release pooled sockets and leave the instance reusable by a later run."""
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def __aenter__(self) -> OpenAIVLMRecognizer:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    def _encode_image(self, image_path: Path) -> str:
        return encode_image_data_uri(image_path, self.config)

    def _encode_sanitized_frame(self, frame_id: str) -> str:
        artifact = self.sanitized_artifacts.get(frame_id)
        if artifact is None:
            raise PrivacyPolicyError(
                f"no Z1 sanitized artifact for frame {frame_id!r}; refusing Z0 upload",
                reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
                decision=PrivacyDecision.BLOCK,
            )
        frozen = artifact.frozen_bytes if isinstance(artifact, PreparedFrameArtifact) else artifact
        return frozen_bytes_to_data_uri(frozen)

    def _encode_frame(self, record: KeyframeRecord) -> str:
        if self._privacy_enabled:
            return self._encode_sanitized_frame(record.frame_id)
        return self._encode_image(Path(record.image_path))

    def _redacted_frame_regions(
        self, keyframes: Sequence[KeyframeRecord]
    ) -> dict[int, int]:
        regions: dict[int, int] = {}
        for index, record in enumerate(keyframes):
            artifact = self.sanitized_artifacts.get(record.frame_id)
            if isinstance(artifact, PreparedFrameArtifact):
                count = len(artifact.artifact_ref.unreadable_regions)
                if count:
                    regions[index] = count
        return regions

    def _build_messages(
        self,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None,
    ) -> list[dict[str, Any]]:
        redacted_frame_regions = self._redacted_frame_regions(keyframes)
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": build_user_prompt(
                    batch_index,
                    keyframes,
                    anchor,
                    redacted_frame_regions=redacted_frame_regions or None,
                ),
            }
        ]
        for index, record in enumerate(keyframes):
            content.append(
                {
                    "type": "text",
                    "text": f"Frame {index} — {record.frame_id} at t={record.timestamp_sec:.3f}s",
                }
            )
            image_url: dict[str, Any] = {
                "url": self._encode_frame(record),
            }
            if self.config.image_detail != "omit":
                image_url["detail"] = self.config.image_detail
            content.append({"type": "image_url", "image_url": image_url})
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]

    async def _post_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._privacy_enabled:
            return await self._post_chat_privacy(payload)
        client = self._get_client()
        attempts = max(1, self.config.max_retries + 1)
        retryer = AsyncRetrying(
            stop=stop_after_attempt(attempts),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=8.0),
            retry=retry_if_exception(_is_retryable_exception),
            reraise=True,
        )
        async for attempt in retryer:
            with attempt:
                response = await client.post(self._endpoint(), json=payload)
                status = response.status_code
                if status == 429 or status >= 500:
                    snippet = _redact_secret(
                        response.text[:400].replace("\n", " "), self.config.api_key
                    )
                    raise _RetryableVLMError(f"HTTP {status} from vision endpoint: {snippet}")
                if status >= 400:
                    snippet = _redact_secret(
                        response.text[:400].replace("\n", " "), self.config.api_key
                    )
                    raise VLMResponseError(f"HTTP {status} from vision endpoint: {snippet}")
                try:
                    parsed = response.json()
                except ValueError as exc:
                    raise VLMResponseError("Vision endpoint returned non-JSON body") from exc
                if not isinstance(parsed, dict):
                    raise VLMResponseError("Vision endpoint returned a non-object JSON body")
                return parsed
        raise VLMResponseError("Vision request failed without a response")  # pragma: no cover

    async def _post_chat_privacy(self, payload: dict[str, Any]) -> dict[str, Any]:
        gateway = self.privacy_gateway
        if gateway is None:
            raise PrivacyPolicyError(
                "Privacy Shield is enabled but no PrivacyGateway was supplied",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                decision=PrivacyDecision.BLOCK,
            )
        outbound = prepare_privacy_payload(
            gateway=gateway,
            url=self._endpoint(),
            model_id=self.config.model,
            purpose=RequestPurpose.RECOGNIZE_BATCH,
            body_bytes=canonical_json_bytes(payload),
            content_type=_PRIVACY_JSON_CONTENT_TYPE,
            api_key=(self.config.api_key or "").strip(),
            job_id=self.privacy_authorization.job_id if self.privacy_authorization else "",
        )
        response = await dispatch_privacy_async(
            gateway=gateway,
            validator=self.privacy_validator,
            payload=outbound,
            authorization=self.privacy_authorization,
            source_classification=self.source_classification,
            cancel_token=self.cancel_token,
        )
        _privacy_response_status_error(response, label="vision")
        try:
            parsed = response.json()
        except ValueError as exc:
            raise VLMResponseError("Vision endpoint returned non-JSON body") from exc
        if not isinstance(parsed, dict):
            raise VLMResponseError("Vision endpoint returned a non-object JSON body")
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
        timestamps = [record.timestamp_sec for record in keyframes]
        frame_ids = [record.frame_id for record in keyframes]
        if not keyframes:
            return BatchRecognitionResult(
                batch_id=batch_id,
                batch_index=batch_index,
                model_name=self.config.model,
                warnings=["No keyframes in batch; nothing to recognize"],
            )

        base_messages = self._build_messages(batch_index, keyframes, anchor)
        format_retries = min(2, max(0, int(self.config.max_retries)))
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_cost = 0.0
        last_error: VLMResponseError | None = None
        last_content = ""
        blocks: list[DocumentBlock] = []
        warnings: list[str] = []

        for attempt_idx in range(format_retries + 1):
            if attempt_idx == 0:
                messages = list(base_messages)
                temperature = self.config.temperature
            else:
                # On the final retry when a sequential anchor was supplied, drop the
                # anchor so a noisy previous code block cannot bias small local VLMs.
                retry_source = (
                    self._build_messages(batch_index, keyframes, None)
                    if (anchor is not None and attempt_idx == format_retries)
                    else base_messages
                )
                repair_instruction = (
                    "IMPORTANT: Your previous output could not be parsed as valid "
                    "Video-Scribe blocks JSON. Return ONLY one strict JSON object of "
                    'the form {"blocks": [...]} with no prose or markdown outside JSON. '
                    'Escape every double quote inside string values as \\" and every '
                    "newline as \\n, and ensure every object/array bracket matches."
                )
                messages = []
                for msg_idx, msg in enumerate(retry_source):
                    if msg_idx == len(retry_source) - 1 and msg.get("role") == "user":
                        msg_content = msg.get("content")
                        if isinstance(msg_content, list):
                            merged_parts = [
                                *msg_content,
                                {"type": "text", "text": repair_instruction},
                            ]
                            messages.append({"role": "user", "content": merged_parts})
                        else:
                            messages.append(
                                {
                                    "role": "user",
                                    "content": f"{msg_content or ''}\n\n{repair_instruction}",
                                }
                            )
                    else:
                        messages.append(msg)
                temperature = min(
                    0.25, max(0.1, float(self.config.temperature) + 0.1 * attempt_idx)
                )
            payload = {
                "model": self.config.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": self.config.max_tokens,
            }
            response = await self._post_chat(payload)
            p_tok, c_tok, req_cost = _extract_usage(
                response,
                input_price=self._input_price,
                output_price=self._output_price,
            )
            total_prompt_tokens += p_tok
            total_completion_tokens += c_tok
            total_cost += req_cost
            attempt_warnings: list[str] = []
            try:
                last_content = _extract_message_content(response)
                parsed = _decode_json_object(last_content)
            except VLMResponseError as exc:
                last_error = exc
                if attempt_idx < format_retries:
                    continue
                raise
            attempt_blocks = parse_blocks_payload(
                parsed,
                keyframes=keyframes,
                batch_id=batch_id,
                warnings=attempt_warnings,
            )
            structural_drop = not attempt_blocks and any(
                "no 'blocks' array" in w or "not a JSON object, skipped" in w
                for w in attempt_warnings
            )
            blocks = attempt_blocks
            warnings = attempt_warnings
            last_error = None
            if structural_drop and attempt_idx < format_retries:
                continue
            break

        if last_error is not None:
            raise last_error
        prompt_tokens = total_prompt_tokens
        completion_tokens = total_completion_tokens
        cost = total_cost
        content = last_content
        if (
            is_local_endpoint(self.config.base_url)
            and self._input_price == 0.0
            and self._output_price == 0.0
        ):
            cost = 0.0
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=frame_ids,
            timestamp_start=min(timestamps),
            timestamp_end=max(timestamps),
            blocks=blocks,
            model_name=self.config.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
            raw_response_excerpt=content[:2000],
            warnings=warnings,
        )


_ARBITER_SYSTEM_PROMPT = """\
You are Video-Scribe's boundary arbiter. Two consecutive recognition batches overlap because the \
screen recording scrolled or flipped pages. You receive the TAIL blocks of the left batch and the \
HEAD blocks of the right batch as JSON.

Return EXACTLY one JSON object:
{"blocks": [ ... ], "detail": "short explanation"}

Rules:
1. Remove duplicated content at the end of the left tail and start of the right head.
2. If a paragraph, table, code block or equation was split across the boundary, merge it into one \
complete block using the schema of the input blocks (keep type, text, headers/rows, language).
3. Preserve reading order and never delete content that exists on only one side. When unsure, keep \
both blocks rather than losing text.
4. Keep the same block JSON schema as the input; do not add commentary outside JSON.
"""


class SyncOpenAIBoundaryArbiter:
    """Synchronous ``BoundaryArbiterFn`` implementation for Stage 4 Level-3 stitching."""

    def __init__(
        self,
        config: RecognitionConfig,
        *,
        model: str | None = None,
        transport: Any = None,
        cancel_token: CancelToken | None = None,
        privacy_gateway: PrivacyGateway | None = None,
        privacy_authorization: AuthorizationRecord | None = None,
        privacy_context: PrivacyContext | None = None,
        privacy_validator: PrivacyValidator | None = None,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
    ) -> None:
        self.config = config
        self.model = (model or config.stitch_model or config.model).strip()
        self._transport = transport
        self._client: Any = None
        self.cancel_token = cancel_token
        self.privacy_gateway = privacy_gateway
        self.privacy_authorization = privacy_authorization
        self.privacy_context = privacy_context
        self.privacy_validator = privacy_validator
        self.source_classification = source_classification
        self._privacy_enabled = bool(
            privacy_gateway is not None
            or (privacy_context is not None and privacy_context.enabled)
        )

    def _endpoint(self) -> str:
        base = (self.config.base_url or "").strip().rstrip("/")
        if not base:
            raise VLMResponseError("Recognition base_url is not configured")
        return f"{base}/chat/completions"

    def _get_client(self) -> Any:
        if self._client is None:
            if not recognition_is_configured(self.config):
                raise VLMResponseError("Recognition API key is not configured")
            self._client = create_passthrough_sync_client(
                timeout=self.config.request_timeout_sec,
                headers=build_auth_headers(self.config),
                transport=self._transport,
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> SyncOpenAIBoundaryArbiter:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _post(self, payload: dict[str, Any], **privacy_kwargs: Any) -> dict[str, Any]:
        if self._privacy_enabled or self._effective_privacy_config().enabled:
            return self._post_privacy(payload, **privacy_kwargs)
        client = self._get_client()
        attempts = max(1, self.config.max_retries + 1)
        retryer = Retrying(
            stop=stop_after_attempt(attempts),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=8.0),
            retry=retry_if_exception(_is_retryable_exception),
            reraise=True,
        )
        for attempt in retryer:
            raise_if_cancelled(self.cancel_token)
            with attempt:
                response = client.post(self._endpoint(), json=payload)
                status = response.status_code
                if status == 429 or status >= 500:
                    snippet = _redact_secret(
                        response.text[:400].replace("\n", " "), self.config.api_key
                    )
                    raise _RetryableVLMError(f"HTTP {status} from arbiter endpoint: {snippet}")
                if status >= 400:
                    snippet = _redact_secret(
                        response.text[:400].replace("\n", " "), self.config.api_key
                    )
                    raise VLMResponseError(f"HTTP {status} from arbiter endpoint: {snippet}")
                parsed = response.json()
                if not isinstance(parsed, dict):
                    raise VLMResponseError("Arbiter endpoint returned a non-object JSON body")
                return parsed
        raise VLMResponseError("Arbiter request failed without a response")  # pragma: no cover

    def _effective_privacy_config(self) -> PrivacyConfig:
        from video_scribe.privacy.governance import load_active_org_policy_with_status

        gateway_config = getattr(self.privacy_gateway, "config", None)
        if gateway_config is not None:
            config = gateway_config
        elif self.privacy_context is not None:
            config = PrivacyConfig.strict_default().model_copy(
                update={
                    "enabled": True,
                    "mode": self.privacy_context.mode,
                    "processing_profile": self.privacy_context.processing_profile,
                }
            )
        else:
            config = PrivacyConfig()
        locked, status = load_active_org_policy_with_status()
        if status.locked_failure:
            raise PrivacyPolicyError(
                "organization privacy policy is locked or unreadable",
                reason_codes=(ReasonCode.OFFLINE_MODE,),
                decision=PrivacyDecision.LOCAL_ONLY,
            )
        if status.locked and locked is not None:
            if not config.enabled:
                config = PrivacyConfig.strict_default()
            config = tighten_with_org_policy(config, locked)
            config = config.model_copy(update={"enabled": True})
        return config

    def _post_privacy(
        self,
        payload: dict[str, Any],
        *,
        processing_profile: ProcessingProfile | None = None,
        payload_profile: Any = None,
        permitted_field_refs: Sequence[str] | None = None,
        task_budget: Any = None,
    ) -> dict[str, Any]:
        gateway = self.privacy_gateway
        if gateway is None:
            raise PrivacyPolicyError(
                "Privacy Shield is enabled but no PrivacyGateway was supplied",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                decision=PrivacyDecision.BLOCK,
            )
        raise_if_cancelled(self.cancel_token)
        outbound = prepare_privacy_payload(
            gateway=gateway,
            url=self._endpoint(),
            model_id=self.model,
            purpose=RequestPurpose.BOUNDARY_ARBITER,
            body_bytes=canonical_json_bytes(payload),
            content_type=_PRIVACY_JSON_CONTENT_TYPE,
            api_key=(self.config.api_key or "").strip(),
            job_id=self.privacy_authorization.job_id if self.privacy_authorization else "",
        )
        response = dispatch_privacy_sync(
            gateway=gateway,
            validator=self.privacy_validator,
            payload=outbound,
            authorization=self.privacy_authorization,
            source_classification=self.source_classification,
            cancel_token=self.cancel_token,
            processing_profile=processing_profile,
            payload_profile=payload_profile,
            permitted_field_refs=permitted_field_refs,
            task_budget=task_budget,
        )
        _privacy_response_status_error(response, label="arbiter")
        parsed = response.json()
        if not isinstance(parsed, dict):
            raise VLMResponseError("Arbiter endpoint returned a non-object JSON body")
        return parsed

    def __call__(
        self,
        left_blocks: list[DocumentBlock],
        right_blocks: list[DocumentBlock],
    ) -> tuple[list[DocumentBlock], str]:
        raise_if_cancelled(self.cancel_token)
        combined = list(left_blocks) + list(right_blocks)
        if not left_blocks or not right_blocks:
            return combined, "arbiter skipped: one side of the boundary was empty"
        if not recognition_is_configured(self.config):
            return combined, "arbiter skipped: no API key configured"

        request_payload = {
            "left_tail": [_block_minimal(block) for block in left_blocks],
            "right_head": [_block_minimal(block) for block in right_blocks],
        }
        messages = [
            {"role": "system", "content": _ARBITER_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(request_payload, ensure_ascii=False, indent=2)
                + "\n\nReturn the merged JSON object now.",
            },
        ]
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": self.config.max_tokens,
        }
        privacy_kwargs: dict[str, Any] = {}
        effective_config = self._effective_privacy_config()
        privacy_active = (
            self._privacy_enabled
            or effective_config.enabled
            or effective_config.mode == PrivacyMode.OFFLINE
        )
        h7_plan = None
        h7_baseline: list[DocumentBlock] | None = None
        if privacy_active:
            effective_profile = effective_config.effective_processing_profile
            if (
                effective_profile == ProcessingProfile.LOCAL_ONLY
                or effective_config.mode == PrivacyMode.OFFLINE
            ):
                raise PrivacyPolicyError(
                    "Privacy profile local_only (or offline mode) forbids boundary arbiter egress",
                    reason_codes=(ReasonCode.OFFLINE_MODE,),
                    decision=PrivacyDecision.LOCAL_ONLY,
                )
            if self.privacy_gateway is None:
                raise PrivacyPolicyError(
                    "Privacy Shield is active but no PrivacyGateway was supplied",
                    reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                    decision=PrivacyDecision.BLOCK,
                )
            if effective_profile in {
                ProcessingProfile.STRUCTURED_ONLY,
                ProcessingProfile.TASK_MINIMAL,
            }:
                engine = self.privacy_gateway.policy_engine
                from video_scribe.privacy.projection import build_h7_task_projection

                now = datetime.now(UTC)
                destinations = list(effective_config.approved_destinations)
                destination_id = (
                    destinations[0].destination_id if destinations else ""
                )
                job_id = (
                    self.privacy_authorization.job_id
                    if self.privacy_authorization is not None
                    else ""
                )
                projection_blocks = [
                    block.model_copy(update={"block_id": f"arb_{index:03d}"})
                    if not block.block_id
                    else block
                    for index, block in enumerate(combined)
                ]
                h7_baseline = projection_blocks
                bundle = build_h7_task_projection(
                    blocks=projection_blocks,
                    processing_profile=effective_profile,
                    task_kind=TaskKind.LAYOUT_POLISH,
                    job_id=job_id,
                    task_id=f"arbiter-{uuid.uuid4().hex[:16]}",
                    model_id=self.model,
                    destination_id=destination_id,
                    source_authorization_ref=(
                        self.privacy_authorization.authorization_id
                        if self.privacy_authorization is not None
                        else ""
                    ),
                    source_classification=self.source_classification,
                    h6_decision_floor=PrivacyDecision.ALLOW,
                    policy_fingerprint=engine.policy_fingerprint,
                    validator_profile="privacy-validator/v1",
                    expiry_utc=(now + timedelta(minutes=5)).isoformat(),
                    purpose=RequestPurpose.BOUNDARY_ARBITER,
                    target_block_ids=[block.block_id for block in projection_blocks],
                    privacy_config=effective_config,
                )
                if bundle.decision != PrivacyDecision.ALLOW:
                    raise PrivacyPolicyError(
                        "H7 boundary projection refused to build a safe payload",
                        reason_codes=bundle.reason_codes,
                        decision=bundle.decision,
                    )
                payload = json.loads(
                    (bundle.wire_body_bytes or b"").decode("utf-8")
                )
                privacy_kwargs = {
                    "processing_profile": effective_profile,
                    "payload_profile": derive_payload_profile(
                        effective_config.mode, effective_profile
                    ),
                    "permitted_field_refs": bundle.plan.permitted_field_refs,
                    "task_budget": bundle.plan.request_budget,
                }
                h7_plan = bundle.plan
        try:
            response = self._post(payload, **privacy_kwargs)
            content = _extract_message_content(response)
            parsed = _decode_json_object(content)
            warnings: list[str] = []
            if h7_plan is not None and h7_baseline is not None:
                try:
                    task_result = StructuredTaskResult.model_validate(parsed)
                except Exception:
                    return combined, (
                        "arbiter response failed schema validation; kept original boundary"
                    )
                from video_scribe.privacy.task_merge import merge_structured_task_result

                merge_report = merge_structured_task_result(
                    h7_baseline, h7_plan, task_result
                )
                if (
                    merge_report.decision != PrivacyDecision.ALLOW
                    or merge_report.all_rejected
                ):
                    return combined, (
                        "arbiter response rejected by structured merge; kept original boundary"
                    )
                merged = list(merge_report.merged_blocks)
                detail = "boundary merged by arbiter"
            else:
                merged = parse_blocks_payload(
                    parsed,
                    keyframes=[],
                    batch_id="arbiter",
                    warnings=warnings,
                )
                if not merged:
                    return combined, (
                        "arbiter returned no usable blocks; kept original boundary"
                    )
                detail = str(
                    parsed.get("detail") or "boundary merged by arbiter"
                ).strip()
                if warnings:
                    detail = f"{detail} ({'; '.join(warnings)})"
            frame_ids: list[str] = []
            timestamps_start: list[float] = []
            timestamps_end: list[float] = []
            for block in combined:
                if block.provenance is None:
                    continue
                for frame_id in block.provenance.frame_ids:
                    if frame_id not in frame_ids:
                        frame_ids.append(frame_id)
                timestamps_start.append(block.provenance.timestamp_start)
                timestamps_end.append(block.provenance.timestamp_end)
            for block in merged:
                block.provenance = ProvenanceRef(
                    frame_ids=frame_ids,
                    timestamp_start=min(timestamps_start, default=0.0),
                    timestamp_end=max(timestamps_end, default=0.0),
                    batch_id="arbiter",
                )
            return merged, detail
        except JobCancelledError:
            raise
        except PrivacyError:
            raise
        except Exception as exc:
            redacted = _redact_secret(str(exc), self.config.api_key)
            return combined, f"arbiter fallback ({exc.__class__.__name__}): {redacted}"[:500]


@dataclass(frozen=True, slots=True)
class VLMHealthCheck:
    """Result of probing an OpenAI-compatible ``/models`` endpoint."""

    provider: str
    base_url: str
    model: str
    is_local: bool
    configured: bool
    reachable: bool
    model_found: bool | None
    available_models: list[str]
    latency_ms: float | None
    error: str | None = None
    hint: str | None = None


def _normalize_model_name(name: str) -> str:
    normalized = name.strip()
    if normalized.endswith(":latest"):
        normalized = normalized[: -len(":latest")]
    return normalized


def _model_is_available(target: str, available: Sequence[str]) -> bool:
    wanted = _normalize_model_name(target)
    return any(_normalize_model_name(candidate) == wanted for candidate in available)


def _is_ollama_thinking_model_tag(model: str) -> bool:
    """Return True when an Ollama model tag is known to default to thinking mode.

    On dense OCR JSON extraction, thinking-default Ollama tags such as
    ``qwen3-vl:8b`` (renderer ``qwen3-vl-thinking``) can spend the entire token
    budget inside ``reasoning`` and return empty ``content``. Non-thinking
    instruct tags (e.g. ``qwen3-vl:8b-instruct``, ``qwen2.5vl:7b``) return False.
    """
    normalized = model.strip().lower()
    if not normalized:
        return False
    name_part, sep, tag_part = normalized.partition(":")
    base_name = name_part.rsplit("/", 1)[-1]
    if base_name.endswith("-thinking") or (sep and "thinking" in tag_part):
        return True
    if base_name == "qwen3-vl":
        return not (sep and "instruct" in tag_part)
    return False


def _health_hint(config: RecognitionConfig, *, is_local: bool) -> str:
    if is_local:
        return (
            "Start the local server (for example `ollama serve`) and pull the model "
            f"(`ollama pull {config.model}`), then retry."
        )
    return (
        "Check recognition.base_url, that the server exposes /v1/models, and that "
        "recognition.api_key / VIDEO_SCRIBE_VLM_API_KEY is valid."
    )


def check_vlm_endpoint(
    config: RecognitionConfig,
    *,
    timeout_sec: float = 10.0,
    transport: Any = None,
    privacy_config: PrivacyConfig | None = None,
    privacy_gateway: PrivacyGateway | None = None,
) -> VLMHealthCheck:
    """Probe the configured endpoint without ever performing real work blindly.

    An unconfigured remote backend performs zero network I/O. Under Privacy
    Shield the probe goes through :meth:`PrivacyGateway.probe`, which refuses
    ``offline`` mode before any socket is opened.
    """
    privacy_on = bool(
        privacy_gateway is not None
        or (privacy_config is not None and privacy_config.enabled)
    )
    if config.provider == "sidecar":
        from video_scribe.recognition.sidecar import check_sidecar_endpoint

        return check_sidecar_endpoint(
            config,
            timeout_sec=timeout_sec,
            transport=transport,
            privacy_config=privacy_config,
            privacy_gateway=privacy_gateway,
        )

    is_local = is_local_endpoint(config.base_url)
    if not recognition_is_configured(config):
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
                "loopback base_url such as http://127.0.0.1:11434/v1."
            ),
        )

    if privacy_config is not None and privacy_config.enabled:
        if privacy_config.mode == PrivacyMode.OFFLINE:
            return _privacy_health_block(config, timeout_error="OFFLINE_MODE")
        if (
            privacy_config.effective_processing_profile
            == ProcessingProfile.LOCAL_ONLY
        ):
            return _privacy_health_block(config, timeout_error="LOCAL_ONLY")

    if privacy_on and privacy_gateway is None:
        return _privacy_health_block(config, timeout_error="PRIVACY_GATEWAY_REQUIRED")

    url = f"{config.base_url.strip().rstrip('/')}/models"
    started = time.perf_counter()
    try:
        if privacy_on:
            response = privacy_gateway.probe(  # type: ignore[union-attr]
                url, model_id=config.model, purpose=RequestPurpose.ENDPOINT_PROBE
            )
        else:
            with create_passthrough_sync_client(
                timeout=timeout_sec,
                headers=build_auth_headers(config),
                transport=transport,
            ) as client:
                response = client.get(url)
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
            hint="Privacy Shield blocked the probe; check approved destinations and mode.",
        )
    except Exception as exc:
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
            error=f"Request failed: {type(exc).__name__}",
            hint=_health_hint(config, is_local=is_local),
        )

    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
    status = response.status_code
    base_result = {
        "provider": config.provider,
        "base_url": config.base_url,
        "model": config.model,
        "is_local": is_local,
        "configured": True,
        "latency_ms": latency_ms,
    }

    if status in {401, 403}:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error=f"Authentication failed (HTTP {status})",
            hint=(
                "Check recognition.api_key / VIDEO_SCRIBE_VLM_API_KEY; local servers "
                "usually need no key."
            ),
        )
    if status == 404:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error="Models endpoint not found (HTTP 404)",
            hint=(
                "Check recognition.base_url; OpenAI-compatible servers expose "
                "<base_url>/models (usually a /v1 prefix)."
            ),
        )
    if status >= 500:
        return VLMHealthCheck(
            **base_result,
            reachable=False,
            model_found=None,
            available_models=[],
            error=f"Server error (HTTP {status})",
            hint=_health_hint(config, is_local=is_local),
        )
    if status >= 400:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error=f"Request rejected (HTTP {status})",
            hint=_health_hint(config, is_local=is_local),
        )
    if status != 200:
        return VLMHealthCheck(
            **base_result,
            reachable=False,
            model_found=None,
            available_models=[],
            error=f"Unexpected HTTP {status}",
            hint=_health_hint(config, is_local=is_local),
        )

    try:
        payload = response.json()
    except ValueError:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error="Models response was not valid JSON",
            hint=_health_hint(config, is_local=is_local),
        )

    models: list[str] = []
    if isinstance(payload, dict):
        for entry in payload.get("data") or []:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                models.append(entry["id"])
        for entry in payload.get("models") or []:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                models.append(entry["name"])

    if not models:
        return VLMHealthCheck(
            **base_result,
            reachable=True,
            model_found=None,
            available_models=[],
            error="Endpoint returned no models",
            hint=_health_hint(config, is_local=is_local),
        )

    model_found = _model_is_available(config.model, models)
    hint: str | None = None
    if not model_found:
        hint = _health_hint(config, is_local=is_local)
    elif config.provider == "ollama" and _is_ollama_thinking_model_tag(config.model):
        hint = (
            f"Warning: '{config.model}' enables thinking mode by default in Ollama and "
            "may exhaust max_tokens before emitting JSON on dense OCR pages. Prefer a "
            "non-thinking instruct tag (e.g. qwen3-vl:8b-instruct or qwen2.5vl:7b) and "
            "start Ollama with OLLAMA_CONTEXT_LENGTH=16384."
        )
    return VLMHealthCheck(
        **base_result,
        reachable=True,
        model_found=model_found,
        available_models=models[:50],
        error=None,
        hint=hint,
    )
