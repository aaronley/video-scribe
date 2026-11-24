"""OpenAI-compatible async Vision backend and synchronous boundary arbiter."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
from PIL import Image
from tenacity import (
    AsyncRetrying,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from video_scribe.config import RecognitionConfig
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


def _decode_json_object(content: str) -> dict[str, Any]:
    """Extract the first JSON object/array from a noisy model response.

    Prefers an inner fenced ```json block and then scans with
    ``json.JSONDecoder.raw_decode`` so prose before or after the payload
    (including stray ``{...}`` examples) cannot break parsing.
    """
    text = content.strip()
    candidates: list[str] = [
        match.group(1).strip() for match in _JSON_FENCED_BLOCK_RE.finditer(text)
    ]
    fence = _JSON_FENCE_RE.match(text)
    if fence:
        candidates.append(fence.group(1).strip())
    candidates.append(text)

    decoder = json.JSONDecoder()
    for candidate in candidates:
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            return {"blocks": parsed}

        start = candidate.find("{")
        while start != -1:
            try:
                parsed, _end = decoder.raw_decode(candidate, start)
            except json.JSONDecodeError:
                start = candidate.find("{", start + 1)
                continue
            if isinstance(parsed, dict):
                return parsed
            start = candidate.find("{", start + 1)
    raise VLMResponseError("Model response did not contain a valid JSON object")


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

        raw_confidence = raw.get("confidence", 1.0)
        try:
            confidence = min(1.0, max(0.0, float(raw_confidence)))
        except (TypeError, ValueError):
            confidence = 1.0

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


class OpenAIVLMRecognizer:
    """Async OpenAI-compatible ``/chat/completions`` vision backend."""

    def __init__(
        self,
        config: RecognitionConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        price_input_per_mtok: float = 0.0,
        price_output_per_mtok: float = 0.0,
    ) -> None:
        self.config = config
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._input_price = price_input_per_mtok
        self._output_price = price_output_per_mtok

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
        if not api_key:
            raise VLMResponseError(
                "Recognition API key is not configured; set VIDEO_SCRIBE_VLM_API_KEY "
                "or recognition.api_key"
            )
        return api_key

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            api_key = self._ensure_api_key()
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.config.request_timeout_sec),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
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
        with Image.open(image_path) as image:
            if image.mode in {"RGBA", "LA"} or (
                image.mode == "P" and "transparency" in image.info
            ):
                rgba = image.convert("RGBA")
                flattened = Image.new("RGB", rgba.size, (255, 255, 255))
                flattened.paste(rgba, mask=rgba.split()[-1])
                image = flattened
            elif image.mode != "RGB":
                image = image.convert("RGB")
            width, height = image.size
            longest = max(width, height)
            limit = self.config.max_image_long_edge
            if longest > limit:
                scale = limit / float(longest)
                resized = (
                    max(1, int(round(width * scale))),
                    max(1, int(round(height * scale))),
                )
                image = image.resize(resized, Image.Resampling.LANCZOS)
            buffer = BytesIO()
            image.save(buffer, format="JPEG", quality=85, optimize=True)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"

    def _build_messages(
        self,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None,
    ) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = [
            {"type": "text", "text": build_user_prompt(batch_index, keyframes, anchor)}
        ]
        for index, record in enumerate(keyframes):
            content.append(
                {
                    "type": "text",
                    "text": f"Frame {index} — {record.frame_id} at t={record.timestamp_sec:.3f}s",
                }
            )
            content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": self._encode_image(Path(record.image_path)),
                        "detail": "high",
                    },
                }
            )
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]

    async def _post_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        client = self._get_client()
        attempts = max(1, self.config.max_retries + 1)
        retryer = AsyncRetrying(
            stop=stop_after_attempt(attempts),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=8.0),
            retry=retry_if_exception_type(
                (httpx.TimeoutException, httpx.TransportError, _RetryableVLMError)
            ),
            reraise=True,
        )
        async for attempt in retryer:
            with attempt:
                response = await client.post(self._endpoint(), json=payload)
                status = response.status_code
                if status == 429 or status >= 500:
                    snippet = response.text[:400].replace("\n", " ")
                    raise _RetryableVLMError(f"HTTP {status} from vision endpoint: {snippet}")
                if status >= 400:
                    snippet = response.text[:400].replace("\n", " ")
                    raise VLMResponseError(f"HTTP {status} from vision endpoint: {snippet}")
                try:
                    parsed = response.json()
                except ValueError as exc:
                    raise VLMResponseError("Vision endpoint returned non-JSON body") from exc
                if not isinstance(parsed, dict):
                    raise VLMResponseError("Vision endpoint returned a non-object JSON body")
                return parsed
        raise VLMResponseError("Vision request failed without a response")  # pragma: no cover

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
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

        payload = {
            "model": self.config.model,
            "messages": self._build_messages(batch_index, keyframes, anchor),
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        response = await self._post_chat(payload)
        content = _extract_message_content(response)
        warnings: list[str] = []
        parsed = _decode_json_object(content)
        blocks = parse_blocks_payload(
            parsed,
            keyframes=keyframes,
            batch_id=batch_id,
            warnings=warnings,
        )
        prompt_tokens, completion_tokens, cost = _extract_usage(
            response,
            input_price=self._input_price,
            output_price=self._output_price,
        )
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
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config
        self.model = (model or config.stitch_model or config.model).strip()
        self._transport = transport
        self._client: httpx.Client | None = None

    def _endpoint(self) -> str:
        base = (self.config.base_url or "").strip().rstrip("/")
        if not base:
            raise VLMResponseError("Recognition base_url is not configured")
        return f"{base}/chat/completions"

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            api_key = (self.config.api_key or "").strip()
            if not api_key:
                raise VLMResponseError("Recognition API key is not configured")
            self._client = httpx.Client(
                timeout=httpx.Timeout(self.config.request_timeout_sec),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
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

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        client = self._get_client()
        attempts = max(1, self.config.max_retries + 1)
        retryer = Retrying(
            stop=stop_after_attempt(attempts),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=8.0),
            retry=retry_if_exception_type(
                (httpx.TimeoutException, httpx.TransportError, _RetryableVLMError)
            ),
            reraise=True,
        )
        for attempt in retryer:
            with attempt:
                response = client.post(self._endpoint(), json=payload)
                status = response.status_code
                if status == 429 or status >= 500:
                    snippet = response.text[:400].replace("\n", " ")
                    raise _RetryableVLMError(f"HTTP {status} from arbiter endpoint: {snippet}")
                if status >= 400:
                    snippet = response.text[:400].replace("\n", " ")
                    raise VLMResponseError(f"HTTP {status} from arbiter endpoint: {snippet}")
                parsed = response.json()
                if not isinstance(parsed, dict):
                    raise VLMResponseError("Arbiter endpoint returned a non-object JSON body")
                return parsed
        raise VLMResponseError("Arbiter request failed without a response")  # pragma: no cover

    def __call__(
        self,
        left_blocks: list[DocumentBlock],
        right_blocks: list[DocumentBlock],
    ) -> tuple[list[DocumentBlock], str]:
        combined = list(left_blocks) + list(right_blocks)
        if not left_blocks or not right_blocks:
            return combined, "arbiter skipped: one side of the boundary was empty"
        if not (self.config.api_key or "").strip():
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
        try:
            response = self._post(payload)
            content = _extract_message_content(response)
            parsed = _decode_json_object(content)
            warnings: list[str] = []
            merged = parse_blocks_payload(
                parsed,
                keyframes=[],
                batch_id="arbiter",
                warnings=warnings,
            )
            if not merged:
                return combined, "arbiter returned no usable blocks; kept original boundary"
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
            detail = str(parsed.get("detail") or "boundary merged by arbiter").strip()
            if warnings:
                detail = f"{detail} ({'; '.join(warnings)})"
            return merged, detail
        except Exception as exc:
            return combined, f"arbiter fallback ({exc.__class__.__name__}): {exc}"[:500]
