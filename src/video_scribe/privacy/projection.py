"""Structured minimal projection plus authorized, Z1-bound figure crop supplements."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image

from video_scribe.config import PrivacyConfig
from video_scribe.privacy._shared import tighten_decision as _tighten
from video_scribe.privacy.cross_page_risk import analyze_cross_page_risk
from video_scribe.privacy.models import (
    AuthorizedFigureCrop,
    ExcludedFieldRecord,
    ImmutableOutboundPayload,
    LocalTaskProjectionPlan,
    PolicyEvaluation,
    PreparedFrameArtifact,
    PrivacyPolicyError,
    StructuredProjectionResult,
    TaskRequestBudget,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.pseudonymizer import Pseudonymizer
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.privacy.subtitle_privacy import (
    LocalAudioSanitizationResult,
    SubtitleSanitizationResult,
    sanitize_subtitle_cues,
)
from video_scribe.privacy.visual_detector import inspect_cropped_figure_z1
from video_scribe.recognition.prompts import build_structured_projection_prompt
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    NormBBox,
    ProvenanceRef,
)
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    OpenAIStructuredMessageAllowlist,
    OpenAIStructuredResponseFormatAllowlist,
    OpenAIStructuredWireEnvelopeAllowlist,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    ProcessingProfile,
    ProjectedTaskBlock,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
    StructuredTaskContent,
    SupportStatus,
    TaskKind,
)

_MAX_SINGLE_CROP_AREA = 0.85
_MAX_FRAME_UNION_AREA = 0.85


@dataclass(frozen=True, slots=True)
class FigureCropCandidate:
    """Requested crop region; bytes are always rebuilt from the verified Z1 artifact."""

    frame_id: str
    bbox_norm: NormBBox


def _add_reason(reasons: list[ReasonCode], code: ReasonCode) -> None:
    if code not in reasons:
        reasons.append(code)


def _rectangle_union_area(boxes: Sequence[NormBBox]) -> float:
    """Exact normalized union area via an x-sweep over rectangle columns."""
    if not boxes:
        return 0.0
    x_edges = sorted({box.x1 for box in boxes} | {box.x2 for box in boxes})
    area = 0.0
    for left, right in zip(x_edges, x_edges[1:], strict=False):
        spans = [
            (box.y1, box.y2)
            for box in boxes
            if box.x1 <= left and box.x2 >= right
        ]
        spans.sort()
        covered = 0.0
        cursor = 0.0
        for start, end in spans:
            start = max(start, cursor)
            if end > start:
                covered += end - start
                cursor = end
        area += covered * (right - left)
    return area


def _crop_from_frozen_bytes(
    frozen_bytes: bytes, bbox: NormBBox
) -> tuple[bytes, tuple[int, int]] | None:
    try:
        with Image.open(io.BytesIO(frozen_bytes)) as image:
            image.load()
            width, height = image.size
            if width <= 0 or height <= 0:
                return None
            left = max(0, min(width - 1, int(bbox.x1 * width)))
            top = max(0, min(height - 1, int(bbox.y1 * height)))
            right = max(left + 1, min(width, int(round(bbox.x2 * width))))
            bottom = max(top + 1, min(height, int(round(bbox.y2 * height))))
            crop = image.convert("RGB").crop((left, top, right, bottom))
            buffer = io.BytesIO()
            crop.save(buffer, format="PNG")
    except Exception:
        return None
    return buffer.getvalue(), (width, height)


def _semantic_context_from_config(cfg: PrivacyConfig) -> SemanticDetectionContext:
    return SemanticDetectionContext(
        semantic_policy=cfg.semantic,
        enabled_languages=tuple(cfg.semantic.enabled_languages),
        multilingual_enabled=bool(cfg.checks.multilingual_semantic),
        min_confidence_for_auto_redact=float(cfg.semantic.min_confidence_for_auto_redact),
    )


def _project_text(
    text: str,
    *,
    source: SourceRef,
    detector: CompositeSemanticDetector,
    pseudonymizer: Pseudonymizer,
    semantic_context: SemanticDetectionContext | None = None,
) -> tuple[str, list[PrivacyFinding], int]:
    if not text:
        return text, [], 0
    findings = detector.detect_text_findings(
        text, source=source, context=semantic_context
    )
    projected = pseudonymizer.pseudonymize_text(text, findings, preserve_syntax=True)
    lost = 0
    if not pseudonymizer.reversible:
        lost = sum(
            end - start
            for finding in findings
            if finding.text_span is not None
            for start, end in [finding.text_span]
            if 0 <= start < end <= len(text)
        )
    return projected, findings, lost


def build_structured_projection(
    blocks: Iterable[DocumentBlock],
    *,
    job_id: str,
    source_id: str,
    policy_engine: PrivacyPolicyEngine,
    authorization: AuthorizationRecord,
    source_classification: SourceClassification,
    pseudonymizer: Pseudonymizer | None = None,
    candidate_figure_crops: Sequence[FigureCropCandidate] = (),
    z1_artifacts_by_frame: Mapping[str, PreparedFrameArtifact] | None = None,
    config: PrivacyConfig | None = None,
    ocr_provider: Any | None = None,
    cancel_token: Any | None = None,
) -> StructuredProjectionResult:
    cfg = config or policy_engine.config
    detector = CompositeSemanticDetector()
    semantic_context = _semantic_context_from_config(cfg)
    active = pseudonymizer
    if active is None:
        active = Pseudonymizer(job_id=job_id, scope="job", reversible=False)
    all_findings: list[PrivacyFinding] = []
    projected_blocks: list[DocumentBlock] = []
    total_chars = 0
    lost_chars = 0

    for block in blocks:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        copy = block.model_copy(deep=True)
        source = SourceRef(
            job_id=job_id,
            source_id=source_id,
            frame_id=block.figure_frame_id,
        )

        copy.text, findings, lost = _project_text(
            copy.text,
            source=source,
            detector=detector,
            pseudonymizer=active,
            semantic_context=semantic_context,
        )
        all_findings.extend(findings)
        total_chars += len(block.text)
        lost_chars += lost

        for index, header in enumerate(list(copy.table_headers)):
            new_text, findings, lost = _project_text(
                header,
                source=source,
                detector=detector,
                pseudonymizer=active,
                semantic_context=semantic_context,
            )
            copy.table_headers[index] = new_text
            total_chars += len(header)
            lost_chars += lost
            all_findings.extend(findings)
        for row_index, row in enumerate(list(copy.table_rows)):
            for cell_index, cell in enumerate(list(row)):
                new_text, findings, lost = _project_text(
                    cell,
                    source=source,
                    detector=detector,
                    pseudonymizer=active,
                    semantic_context=semantic_context,
                )
                copy.table_rows[row_index][cell_index] = new_text
                total_chars += len(cell)
                lost_chars += lost
                all_findings.extend(findings)
        if copy.mermaid_code:
            original = copy.mermaid_code
            copy.mermaid_code, findings, lost = _project_text(
                original,
                source=source,
                detector=detector,
                pseudonymizer=active,
                semantic_context=semantic_context,
            )
            total_chars += len(original)
            lost_chars += lost
            all_findings.extend(findings)
        if copy.heading_numbering:
            original = copy.heading_numbering
            copy.heading_numbering, findings, lost = _project_text(
                original,
                source=source,
                detector=detector,
                pseudonymizer=active,
                semantic_context=semantic_context,
            )
            total_chars += len(original)
            lost_chars += lost
            all_findings.extend(findings)
        projected_blocks.append(copy)

    authorized_crops, crop_reasons = _authorize_figure_crops(
        candidate_figure_crops,
        z1_artifacts_by_frame=z1_artifacts_by_frame or {},
        job_id=job_id,
        source_id=source_id,
        policy_engine=policy_engine,
        config=cfg,
        ocr_provider=ocr_provider,
        cancel_token=cancel_token,
    )

    evaluation: PolicyEvaluation = policy_engine.evaluate_findings(
        all_findings,
        source_classification=source_classification,
        authorization=authorization,
        purpose=RequestPurpose.RECOGNIZE_BATCH,
    )
    decision = evaluation.decision
    reasons = list(evaluation.reason_codes)
    for code in crop_reasons:
        _add_reason(reasons, code)
    if crop_reasons:
        decision = _tighten(decision, PrivacyDecision.REVIEW)

    if total_chars == 0:
        retention = 1.0
    else:
        retention = max(0.0, (total_chars - lost_chars) / total_chars)
    if total_chars > 0 and retention < cfg.projection.min_body_retention_ratio:
        _add_reason(reasons, ReasonCode.CONTENT_LOSS)
        decision = _tighten(decision, PrivacyDecision.REVIEW)

    return StructuredProjectionResult(
        decision=decision,
        reason_codes=tuple(reasons),
        policy_fingerprint=policy_engine.policy_fingerprint,
        projected_blocks=tuple(projected_blocks),
        authorized_crops=tuple(authorized_crops),
        findings=tuple(all_findings),
        body_retention_ratio=retention,
        mapping_epoch=pseudonymizer.mapping_epoch() if pseudonymizer is not None else "",
    )


def _authorize_figure_crops(
    candidates: Sequence[FigureCropCandidate],
    *,
    z1_artifacts_by_frame: Mapping[str, PreparedFrameArtifact],
    job_id: str,
    source_id: str,
    policy_engine: PrivacyPolicyEngine,
    config: PrivacyConfig,
    ocr_provider: Any | None,
    cancel_token: Any | None,
) -> tuple[list[AuthorizedFigureCrop], list[ReasonCode]]:
    reasons: list[ReasonCode] = []
    if not candidates:
        return [], reasons
    if not config.projection.allow_authorized_figure_crops:
        _add_reason(reasons, ReasonCode.CONTENT_LOSS)
        return [], reasons

    accepted: list[AuthorizedFigureCrop] = []
    seen_boxes: dict[str, list[NormBBox]] = {}
    fingerprint = policy_engine.policy_fingerprint
    for candidate in candidates:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        frame_id = str(candidate.frame_id)
        bbox = candidate.bbox_norm
        artifact = z1_artifacts_by_frame.get(frame_id)
        if artifact is None:
            _add_reason(reasons, ReasonCode.CONTENT_LOSS)
            continue
        boxes = seen_boxes.setdefault(frame_id, [])
        candidate_boxes = [*boxes, bbox]
        area = (bbox.x2 - bbox.x1) * (bbox.y2 - bbox.y1)
        if area >= _MAX_SINGLE_CROP_AREA or _rectangle_union_area(candidate_boxes) >= (
            _MAX_FRAME_UNION_AREA
        ):
            _add_reason(reasons, ReasonCode.CONTENT_LOSS)
            continue
        if len(accepted) >= config.projection.max_figure_crops_per_batch:
            _add_reason(reasons, ReasonCode.CONTENT_LOSS)
            continue
        reference = artifact.artifact_ref
        if (
            reference.frame_id not in {None, frame_id}
            or reference.policy_fingerprint != fingerprint
            or hashlib.sha256(artifact.frozen_bytes).hexdigest() != reference.sha256
        ):
            _add_reason(reasons, ReasonCode.CONTENT_LOSS)
            continue
        cropped = _crop_from_frozen_bytes(artifact.frozen_bytes, bbox)
        if cropped is None:
            _add_reason(reasons, ReasonCode.UNSUPPORTED_FORMAT)
            continue
        crop_bytes, frame_size = cropped
        inspection = inspect_cropped_figure_z1(
            crop_bytes,
            frame_source=SourceRef(
                job_id=job_id, source_id=source_id, frame_id=frame_id
            ),
            figure_bbox=bbox,
            frame_size=frame_size,
            frame_unreadable_regions=reference.unreadable_regions,
            ocr_provider=ocr_provider,
            cancel_token=cancel_token,
        )
        if not inspection.safe_to_emit:
            _add_reason(reasons, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
            continue
        boxes.append(bbox)
        accepted.append(
            AuthorizedFigureCrop(
                frame_id=frame_id,
                bbox_norm=bbox,
                z1_artifact=artifact,
                crop_bytes=crop_bytes,
                crop_sha256=hashlib.sha256(crop_bytes).hexdigest(),
                content_type="image/png",
                redaction_uncertain=inspection.redaction_uncertain,
            )
        )
    return accepted, reasons


def _block_payload(block: DocumentBlock) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "block_id": block.block_id,
        "block_type": block.block_type.value,
        "text": block.text,
        "redaction_uncertain": block.redaction_uncertain,
    }
    if block.heading_level is not None:
        payload["heading_level"] = block.heading_level
    if block.heading_numbering is not None:
        payload["heading_numbering"] = block.heading_numbering
    if block.code_language is not None:
        payload["code_language"] = block.code_language
    if block.table_headers:
        payload["table_headers"] = list(block.table_headers)
    if block.table_rows:
        payload["table_rows"] = [list(row) for row in block.table_rows]
    if block.mermaid_code is not None:
        payload["mermaid_code"] = block.mermaid_code
    if block.block_type.value == "equation":
        payload["equation_display"] = block.equation_display
    return payload


def build_structured_outbound_payload(
    projection: StructuredProjectionResult,
    *,
    destination_id: str,
    model_id: str,
    normalized_url: str,
    job_id: str,
    purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
) -> ImmutableOutboundPayload:
    if projection.decision != PrivacyDecision.ALLOW:
        raise PrivacyPolicyError(
            f"structured projection is not dispatchable: {projection.decision.value}",
            reason_codes=projection.reason_codes,
            decision=projection.decision,
        )
    figures: list[dict[str, Any]] = []
    artifact_refs: list[Any] = []
    seen_refs: set[str] = set()
    for crop in projection.authorized_crops:
        figures.append(
            {
                "frame_id": crop.frame_id,
                "bbox_norm": [
                    crop.bbox_norm.x1,
                    crop.bbox_norm.y1,
                    crop.bbox_norm.x2,
                    crop.bbox_norm.y2,
                ],
                "content_type": crop.content_type,
                "crop_sha256": crop.crop_sha256,
                "data_uri": "data:"
                + crop.content_type
                + ";base64,"
                + base64.b64encode(crop.crop_bytes).decode("ascii"),
                "redaction_uncertain": crop.redaction_uncertain,
            }
        )
        reference = crop.z1_artifact.artifact_ref
        if reference.artifact_id not in seen_refs:
            seen_refs.add(reference.artifact_id)
            artifact_refs.append(reference)
    body = {
        "structured_projection": True,
        "prompt": build_structured_projection_prompt(
            block_count=len(projection.projected_blocks),
            figure_count=len(figures),
        ),
        "blocks": [_block_payload(block) for block in projection.projected_blocks],
        "figures": figures,
    }
    body_bytes = json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return ImmutableOutboundPayload(
        method="POST",
        normalized_url=normalized_url,
        destination_id=destination_id,
        model_id=model_id,
        purpose=purpose,
        content_type="application/json; charset=utf-8",
        body_bytes=body_bytes,
        job_id=job_id,
        artifact_refs=tuple(artifact_refs),
    )


DEFAULT_H7_SYSTEM_PROMPT = (
    "You are a document structure assistant. Return one JSON object matching "
    "schema h7.result.v1. Preserve every number, sign, unit, placeholder, and "
    "code token exactly as provided. Never invent content."
)


@dataclass(frozen=True, slots=True)
class H7ProjectionBundle:
    """Clean-room B/C projection: zero-media wire envelope plus local-only plan."""

    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]
    plan: LocalTaskProjectionPlan | None = None
    content: StructuredTaskContent | None = None
    wire_envelope: OpenAIStructuredWireEnvelopeAllowlist | None = None
    wire_body_bytes: bytes = b""
    excluded_refs_and_reasons: tuple[ExcludedFieldRecord, ...] = ()


def compute_baseline_block_digest(block: DocumentBlock) -> str:
    """Deterministic SHA-256 over the baseline text/table/heading/code fields."""
    canonical = {
        "block_id": block.block_id,
        "block_type": block.block_type.value,
        "text": block.text,
        "heading_level": block.heading_level,
        "heading_numbering": block.heading_numbering,
        "code_language": block.code_language,
        "table_headers": list(block.table_headers),
        "table_rows": [list(row) for row in block.table_rows],
        "equation_display": block.equation_display,
        "mermaid_code": block.mermaid_code or "",
    }
    encoded = json.dumps(
        canonical, sort_keys=True, ensure_ascii=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _h7_failure(
    decision: PrivacyDecision,
    codes: Sequence[ReasonCode],
    *,
    plan: LocalTaskProjectionPlan | None = None,
    excluded: Sequence[ExcludedFieldRecord] = (),
) -> H7ProjectionBundle:
    return H7ProjectionBundle(
        decision=decision,
        reason_codes=tuple(dict.fromkeys(codes)),
        plan=plan,
        excluded_refs_and_reasons=tuple(excluded),
    )


def _h7_primary_allowed(task_kind: TaskKind, block_type: BlockType) -> bool:
    if block_type == BlockType.FIGURE:
        return task_kind == TaskKind.CHART_REBUILD
    if task_kind == TaskKind.TABLE_REBUILD:
        return block_type == BlockType.TABLE
    if task_kind == TaskKind.EQUATION_EXPLAIN:
        return block_type == BlockType.EQUATION
    if task_kind == TaskKind.OCR_REPAIR:
        return block_type in {
            BlockType.HEADING,
            BlockType.PARAGRAPH,
            BlockType.LIST,
            BlockType.CODE,
            BlockType.EQUATION,
        }
    return True


def _project_task_block(
    block: DocumentBlock,
    *,
    is_context_neighbor: bool,
    symbol_definitions: Mapping[str, str] | None = None,
    chart_nodes: Sequence[str] = (),
    chart_edges: Sequence[tuple[str, str, str]] = (),
    chart_series_labels: Sequence[str] = (),
) -> ProjectedTaskBlock:
    if is_context_neighbor:
        return ProjectedTaskBlock(
            block_id=block.block_id or "block",
            block_type=block.block_type,
            text=block.text,
            heading_level=None,
            heading_numbering=None,
            code_language=None,
            table_headers=(),
            table_rows=(),
            equation_display=None,
            ocr_confidence=block.confidence,
            is_context_neighbor=True,
            redaction_uncertain=block.redaction_uncertain,
        )
    return ProjectedTaskBlock(
        block_id=block.block_id or "block",
        block_type=block.block_type,
        text=block.text,
        heading_level=block.heading_level,
        heading_numbering=block.heading_numbering,
        code_language=block.code_language,
        table_headers=tuple(block.table_headers),
        table_rows=tuple(tuple(row) for row in block.table_rows),
        equation_display=block.equation_display,
        symbol_definitions=dict(symbol_definitions or {}),
        chart_nodes=tuple(chart_nodes),
        chart_edges=tuple(chart_edges),
        chart_series_labels=tuple(chart_series_labels),
        ocr_confidence=block.confidence,
        is_context_neighbor=is_context_neighbor,
        redaction_uncertain=block.redaction_uncertain,
    )


def _permitted_refs_for(block: ProjectedTaskBlock) -> tuple[str, ...]:
    """Emit only the minimal block-type-specific fields actually populated."""
    refs: list[str] = []
    if block.text or block.block_type in {
        BlockType.PARAGRAPH,
        BlockType.HEADING,
        BlockType.LIST,
        BlockType.CODE,
    }:
        refs.append(f"{block.block_id}:text")
    if block.heading_level is not None or block.heading_numbering:
        refs.append(f"{block.block_id}:heading")
    if block.code_language:
        refs.append(f"{block.block_id}:code")
    if block.table_headers or block.table_rows:
        refs.append(f"{block.block_id}:table")
    if (
        block.equation_display
        or block.block_type == BlockType.EQUATION
        or block.symbol_definitions
    ):
        refs.append(f"{block.block_id}:equation")
    if (
        block.block_type == BlockType.FIGURE
        or block.chart_nodes
        or block.chart_edges
        or block.chart_series_labels
    ):
        refs.append(f"{block.block_id}:chart")
    return tuple(refs)


def _projected_char_count(blocks: Sequence[ProjectedTaskBlock]) -> int:
    total = 0
    for block in blocks:
        total += len(block.text) + len(block.heading_numbering or "")
        total += len(block.code_language or "")
        total += sum(len(cell) for cell in block.table_headers)
        total += sum(len(cell) for row in block.table_rows for cell in row)
        total += sum(len(key) + len(value) for key, value in block.symbol_definitions.items())
        total += sum(len(item) for item in block.chart_nodes)
        total += sum(len(item) for edge in block.chart_edges for item in edge)
        total += sum(len(item) for item in block.chart_series_labels)
    return total


def _record_stripped_fields(
    block: DocumentBlock, excluded: list[ExcludedFieldRecord]
) -> None:
    for field_name in ("figure_asset_path", "figure_frame_id", "figure_bbox"):
        if getattr(block, field_name, None) is not None:
            excluded.append(
                ExcludedFieldRecord(
                    block.block_id,
                    field_name,
                    ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE,
                )
            )
    if block.provenance is not None:
        excluded.append(
            ExcludedFieldRecord(
                block.block_id,
                "provenance",
                ReasonCode.RESIDUAL_SENSITIVE_CONTENT,
            )
        )


_MERMAID_NODE_ID_RE = re.compile(r"^\s*(?P<id>[A-Za-z_][\w.-]*)")
_MERMAID_DIRECTIVE_RE = re.compile(
    r"(?P<kw>"
    r"(?:graph|flowchart(?:-[a-z0-9]+)?|end|direction|classdef|class|style|linkstyle|click)"
    r"(?=\s|;|$)"
    r"|subgraph(?=\s|\[|\"|;|$)"
    r"|acctitle(?=\s|:|$)"
    r"|accdescr(?=\s|:|\{|$)"
    r")",
    re.IGNORECASE,
)
_MERMAID_CHAINABLE_DIRECTIVES = frozenset({"graph", "flowchart", "subgraph", "end", "direction"})
_MERMAID_OPEN_BRACKETS = frozenset({"[", "(", "{"})
_MERMAID_CLOSE_TO_OPEN: dict[str, str] = {"]": "[", ")": "(", "}": "{"}
_MERMAID_MAX_EDGES_PER_HOP = 64
_MERMAID_MAX_NODES = 256
_MERMAID_MAX_EDGES = 512
_MERMAID_MAX_STATEMENT_LINES = 16
_MERMAID_MAX_STATEMENT_CHARS = 2048
_MERMAID_MAX_INPUT_CHARS = 65_536


def _mapping_value(source: Any, key: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(key)
    return getattr(source, key, None)


def _clean_mermaid_label(raw: str) -> str:
    """Normalize whitespace and strip matching outer quotes without silently truncating."""
    cleaned = re.sub(r"\s+", " ", raw).strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _scan_mermaid_arrow_or_dashes(text: str, idx: int) -> tuple[bool, int, str]:
    """Scan a contiguous run of ``-`` at ``idx`` in O(run_len).

    Returns ``(is_arrow, next_idx, edge_label)``. When ``is_arrow`` is False,
    ``next_idx`` skips the full hyphen run so callers stay strictly O(N).
    """
    n = len(text)
    j = idx
    while j < n and text[j] == "-":
        j += 1
    if j - idx < 2 or j >= n or text[j] != ">":
        return False, j, ""
    j += 1
    while j < n and text[j].isspace():
        j += 1
    label = ""
    if j < n and text[j] == "|":
        end_pipe = text.find("|", j + 1)
        if end_pipe != -1:
            candidate = text[j + 1 : end_pipe]
            if "%%" not in candidate:
                label = candidate
                j = end_pipe + 1
                while j < n and text[j].isspace():
                    j += 1
    return True, j, label


def _scan_mermaid_statement_segment(
    line: str,
    start: int,
    stack: list[str],
    counts: dict[str, int],
    in_quote: bool,
    quote_allowed: bool,
) -> tuple[str, int, bool, bool, bool, bool]:
    """Scan one statement segment from ``start`` until top-level ``;``, ``%%``, or EOL in O(N).

    Returns ``(piece, next_idx, end_statement, in_quote, quote_allowed, started_init_block)``.
    """
    n = len(line)
    idx = start
    while idx < n:
        ch = line[idx]
        if in_quote:
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == '"':
                in_quote = False
            idx += 1
            continue
        if not stack and ch == "-":
            _, next_idx, _ = _scan_mermaid_arrow_or_dashes(line, idx)
            idx = next_idx
            quote_allowed = False
            continue
        if ch == "%" and idx + 1 < n and line[idx + 1] == "%":
            if idx + 2 < n and line[idx + 2] == "{":
                close_idx = line.find("}%%", idx + 3)
                if close_idx == -1:
                    return line[start:idx].rstrip(), n, True, in_quote, False, True
                return line[start:idx].rstrip(), close_idx + 3, True, in_quote, False, False
            return line[start:idx].rstrip(), n, False, in_quote, quote_allowed, False
        if ch == ";" and not stack:
            return line[start:idx].rstrip(), idx + 1, True, in_quote, False, False
        if ch == '"' and quote_allowed:
            in_quote = True
            quote_allowed = False
            idx += 1
            continue
        if ch in _MERMAID_OPEN_BRACKETS:
            # Allow opening quote only at outer node opener or adjacent double-shape opener
            quote_allowed = (not stack) or quote_allowed
            stack.append(ch)
            counts[ch] += 1
        elif ch in _MERMAID_CLOSE_TO_OPEN:
            opener = _MERMAID_CLOSE_TO_OPEN[ch]
            if counts[opener] > 0:
                while stack:
                    popped = stack.pop()
                    counts[popped] -= 1
                    if popped == opener:
                        break
            quote_allowed = False
        elif not ch.isspace():
            quote_allowed = False
        idx += 1
    return line[start:].rstrip(), n, False, in_quote, quote_allowed, False


def _advance_directive_skip_state(
    text: str,
    start: int,
    stack: list[str],
    counts: dict[str, int],
    in_quote: bool,
    *,
    stop_on_semicolon: bool = False,
) -> tuple[int, bool, bool]:
    """Track open brackets/quotes across skipped directives in O(N).

    Returns ``(next_idx, in_quote, started_init_block)``.
    """
    n = len(text)
    idx = start
    quote_allowed = True
    while idx < n:
        ch = text[idx]
        if in_quote:
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == '"':
                in_quote = False
            idx += 1
            continue
        if ch == "%" and idx + 1 < n and text[idx + 1] == "%":
            if idx + 2 < n and text[idx + 2] == "{":
                close_idx = text.find("}%%", idx + 3)
                if close_idx == -1:
                    return n, in_quote, True
                idx = close_idx + 3
                continue
            return n, in_quote, False
        if stop_on_semicolon and ch == ";" and not stack:
            return idx + 1, in_quote, False
        if ch == '"' and quote_allowed:
            in_quote = True
            quote_allowed = False
        elif ch in _MERMAID_OPEN_BRACKETS:
            stack.append(ch)
            counts[ch] += 1
            quote_allowed = True
        elif ch in _MERMAID_CLOSE_TO_OPEN:
            opener = _MERMAID_CLOSE_TO_OPEN[ch]
            if counts[opener] > 0:
                while stack:
                    popped = stack.pop()
                    counts[popped] -= 1
                    if popped == opener:
                        break
            quote_allowed = False
        else:
            quote_allowed = not (ch.isalnum() or ch == "_")
        idx += 1
    return n, in_quote, False


def _join_mermaid_multiline_statements(mermaid: str) -> list[str]:
    """Join continuation lines inside unclosed Mermaid node brackets with strict bounds."""
    if not isinstance(mermaid, str) or not mermaid or len(mermaid) > _MERMAID_MAX_INPUT_CHARS:
        return []
    mermaid = mermaid.lstrip("\ufeff")
    statements: list[str] = []
    buf: list[str] = []
    buf_chars = 0
    stack: list[str] = []
    counts = {"[": 0, "(": 0, "{": 0}
    in_quote = False
    quote_allowed = False

    skip_stack: list[str] = []
    skip_counts = {"[": 0, "(": 0, "{": 0}
    skip_in_quote = False
    in_frontmatter = False
    in_init_block = False
    seen_content = False

    def flush_buf() -> None:
        nonlocal buf_chars, in_quote, quote_allowed
        if buf:
            statements.append(" ".join(buf))
            buf.clear()
            buf_chars = 0
        stack.clear()
        counts["["] = 0
        counts["("] = 0
        counts["{"] = 0
        in_quote = False
        quote_allowed = False

    # Strict CR/LF line splitting so control chars (\x0b, \x0c, \x85) never split %% comments.
    for raw_line in mermaid.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        raw_stripped = raw_line.strip()
        if not raw_stripped:
            continue

        # YAML frontmatter at top of Mermaid block (--- ... ---)
        if not seen_content and raw_stripped == "---":
            in_frontmatter = True
            seen_content = True
            continue
        if in_frontmatter:
            if raw_stripped == "---":
                in_frontmatter = False
            continue
        seen_content = True

        pos = 0
        line_len = len(raw_stripped)

        # Resume/close multi-line %%{ init: ... }%% block; continue scanning remainder of line!
        if in_init_block:
            close_idx = raw_stripped.find("}%%", pos)
            if close_idx == -1:
                continue
            in_init_block = False
            pos = close_idx + 3
            while pos < line_len and raw_stripped[pos].isspace():
                pos += 1
            if pos >= line_len:
                continue

        # Full-line %% comment (when outside an active quoted label and not %%{ init block)
        if (
            pos == 0
            and not in_quote
            and raw_stripped.startswith("%%")
            and not raw_stripped.startswith("%%{")
        ):
            if not (skip_stack or skip_in_quote):
                flush_buf()
            continue

        # Continuation lines of a multi-line directive (accDescr { ... }, subgraph ..., click ...)
        # Fail closed: remain in skip mode until brackets/quotes genuinely close (or EOF).
        if skip_stack or skip_in_quote:
            _, skip_in_quote, started_init = _advance_directive_skip_state(
                raw_stripped,
                pos,
                skip_stack,
                skip_counts,
                skip_in_quote,
                stop_on_semicolon=False,
            )
            if started_init:
                in_init_block = True
            continue

        # Process top-level ';'-separated segments and inline %%{...}%% blocks in one O(N) pass.
        while pos < line_len:
            while pos < line_len and raw_stripped[pos].isspace():
                pos += 1
            if pos >= line_len:
                break

            # Handle '%%{...}%%' init blocks and '%%' comments outside an active quoted label
            if not in_quote and raw_stripped.startswith("%%", pos):
                if pos + 2 < line_len and raw_stripped[pos + 2] == "{":
                    flush_buf()
                    close_idx = raw_stripped.find("}%%", pos + 3)
                    if close_idx == -1:
                        in_init_block = True
                        break
                    pos = close_idx + 3
                    continue
                flush_buf()
                break

            # Match Mermaid directives when outside an active quoted label.
            if not in_quote:
                dir_match = _MERMAID_DIRECTIVE_RE.match(raw_stripped, pos)
                if dir_match is not None:
                    flush_buf()
                    kw = dir_match.group("kw").lower()
                    chainable = kw in _MERMAID_CHAINABLE_DIRECTIVES or kw.startswith("flowchart-")
                    pos, skip_in_quote, started_init = _advance_directive_skip_state(
                        raw_stripped,
                        dir_match.end(),
                        skip_stack,
                        skip_counts,
                        False,
                        stop_on_semicolon=chainable,
                    )
                    if started_init:
                        in_init_block = True
                        break
                    if skip_stack or skip_in_quote:
                        break
                    continue

            # Enforce statement caps BEFORE scanning the incoming segment.
            if buf and (
                len(buf) >= _MERMAID_MAX_STATEMENT_LINES
                or buf_chars + (line_len - pos) + 1 > _MERMAID_MAX_STATEMENT_CHARS
            ):
                flush_buf()
                # Re-evaluate %% / directives now that buf is freshly flushed.
                if raw_stripped.startswith("%%", pos):
                    if pos + 2 < line_len and raw_stripped[pos + 2] == "{":
                        close_idx = raw_stripped.find("}%%", pos + 3)
                        if close_idx == -1:
                            in_init_block = True
                            break
                        pos = close_idx + 3
                        continue
                    break
                dir_match = _MERMAID_DIRECTIVE_RE.match(raw_stripped, pos)
                if dir_match is not None:
                    kw = dir_match.group("kw").lower()
                    chainable = kw in _MERMAID_CHAINABLE_DIRECTIVES or kw.startswith("flowchart-")
                    pos, skip_in_quote, started_init = _advance_directive_skip_state(
                        raw_stripped,
                        dir_match.end(),
                        skip_stack,
                        skip_counts,
                        False,
                        stop_on_semicolon=chainable,
                    )
                    if started_init:
                        in_init_block = True
                        break
                    if skip_stack or skip_in_quote:
                        break
                    continue

            piece, next_pos, end_stmt, in_quote, quote_allowed, started_init = (
                _scan_mermaid_statement_segment(
                    raw_stripped, pos, stack, counts, in_quote, quote_allowed
                )
            )
            pos = next_pos
            piece = piece.strip()
            if piece:
                buf.append(piece)
                buf_chars += len(piece) + (1 if len(buf) > 1 else 0)
            if end_stmt or (not stack and not in_quote):
                flush_buf()
            elif (
                len(buf) >= _MERMAID_MAX_STATEMENT_LINES
                or buf_chars >= _MERMAID_MAX_STATEMENT_CHARS
            ):
                flush_buf()
            if started_init:
                in_init_block = True
                break

    if buf:
        flush_buf()

    return [stmt for stmt in statements if stmt and _MERMAID_DIRECTIVE_RE.match(stmt, 0) is None]


def _split_mermaid_top_level_arrows(line: str) -> tuple[list[str], list[str]]:
    """Split a Mermaid statement on top-level ``-->`` (and optional ``|label|``) in O(N)."""
    segments: list[str] = []
    edge_labels: list[str] = []
    stack: list[str] = []
    counts = {"[": 0, "(": 0, "{": 0}
    in_quote = False
    quote_allowed = False
    start = 0
    idx = 0
    n = len(line)
    while idx < n:
        ch = line[idx]
        if in_quote:
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == '"':
                in_quote = False
            idx += 1
            continue
        if not stack and ch == "-":
            is_arrow, next_idx, label = _scan_mermaid_arrow_or_dashes(line, idx)
            if is_arrow:
                segments.append(line[start:idx].strip())
                edge_labels.append(_clean_mermaid_label(label))
                idx = next_idx
                start = idx
                quote_allowed = False
                continue
            idx = next_idx
            quote_allowed = False
            continue
        if ch == '"' and quote_allowed:
            in_quote = True
            quote_allowed = False
            idx += 1
            continue
        if ch in _MERMAID_OPEN_BRACKETS:
            quote_allowed = (not stack) or quote_allowed
            stack.append(ch)
            counts[ch] += 1
        elif ch in _MERMAID_CLOSE_TO_OPEN:
            opener = _MERMAID_CLOSE_TO_OPEN[ch]
            if counts[opener] > 0:
                while stack:
                    popped = stack.pop()
                    counts[popped] -= 1
                    if popped == opener:
                        break
            quote_allowed = False
        elif not ch.isspace():
            quote_allowed = False
        idx += 1
    if not edge_labels:
        return [line.strip()], []
    segments.append(line[start:].strip())
    return segments, edge_labels


def _split_mermaid_amp_group(segment: str) -> list[str]:
    """Split a Mermaid node group on top-level ``&`` outside brackets and quotes in O(N)."""
    parts: list[str] = []
    stack: list[str] = []
    counts = {"[": 0, "(": 0, "{": 0}
    in_quote = False
    quote_allowed = False
    start = 0
    idx = 0
    n = len(segment)
    while idx < n:
        ch = segment[idx]
        if in_quote:
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == '"':
                in_quote = False
            idx += 1
            continue
        if ch == '"' and quote_allowed:
            in_quote = True
            quote_allowed = False
            idx += 1
            continue
        if ch in _MERMAID_OPEN_BRACKETS:
            quote_allowed = (not stack) or quote_allowed
            stack.append(ch)
            counts[ch] += 1
        elif ch in _MERMAID_CLOSE_TO_OPEN:
            opener = _MERMAID_CLOSE_TO_OPEN[ch]
            if counts[opener] > 0:
                while stack:
                    popped = stack.pop()
                    counts[popped] -= 1
                    if popped == opener:
                        break
            quote_allowed = False
        elif ch == "&" and not stack:
            chunk = segment[start:idx].strip()
            if chunk:
                parts.append(chunk)
            start = idx + 1
            quote_allowed = False
        elif not ch.isspace():
            quote_allowed = False
        idx += 1
    tail = segment[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _is_full_span_bracket_pair(text: str) -> bool:
    """Return True iff ``text[0]`` matches ``text[-1]`` across the entire span."""
    n = len(text)
    if n < 2 or text[0] not in _MERMAID_OPEN_BRACKETS:
        return False
    if _MERMAID_CLOSE_TO_OPEN.get(text[-1]) != text[0]:
        return False
    stack: list[str] = [text[0]]
    counts = {"[": 0, "(": 0, "{": 0}
    counts[text[0]] = 1
    in_quote = False
    quote_allowed = True
    idx = 1
    while idx < n:
        ch = text[idx]
        if in_quote:
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == '"':
                in_quote = False
            idx += 1
            continue
        if ch == '"' and quote_allowed:
            in_quote = True
            quote_allowed = False
            idx += 1
            continue
        if ch in _MERMAID_OPEN_BRACKETS:
            quote_allowed = (not stack) or quote_allowed
            stack.append(ch)
            counts[ch] += 1
        elif ch in _MERMAID_CLOSE_TO_OPEN:
            opener = _MERMAID_CLOSE_TO_OPEN[ch]
            if counts[opener] > 0:
                while stack:
                    popped = stack.pop()
                    counts[popped] -= 1
                    if popped == opener:
                        break
                if not stack:
                    return idx == n - 1
            quote_allowed = False
        elif not ch.isspace():
            quote_allowed = False
        idx += 1
    return False


def _parse_mermaid_node_token(part: str) -> tuple[str, str | None] | None:
    """Parse one Mermaid node token ``ID`` or ``ID[label]`` linearly without backtracking."""
    match = _MERMAID_NODE_ID_RE.match(part)
    if match is None:
        return None
    node_id = match.group("id")
    idx = match.end()
    n = len(part)
    while idx < n and part[idx].isspace():
        idx += 1
    if idx >= n or part[idx] not in _MERMAID_OPEN_BRACKETS:
        return node_id, None

    outer_opener = part[idx]
    stack: list[str] = [outer_opener]
    counts = {"[": 0, "(": 0, "{": 0}
    counts[outer_opener] = 1
    in_quote = False
    quote_allowed = True
    pos = idx + 1
    close_idx = -1
    while pos < n:
        ch = part[pos]
        if in_quote:
            if ch == "\\" and pos + 1 < n:
                pos += 2
                continue
            if ch == '"':
                in_quote = False
            pos += 1
            continue
        if ch == '"' and quote_allowed:
            in_quote = True
            quote_allowed = False
            pos += 1
            continue
        if ch in _MERMAID_OPEN_BRACKETS:
            quote_allowed = (not stack) or quote_allowed
            stack.append(ch)
            counts[ch] += 1
        elif ch in _MERMAID_CLOSE_TO_OPEN:
            opener = _MERMAID_CLOSE_TO_OPEN[ch]
            if counts[opener] > 0:
                while stack:
                    popped = stack.pop()
                    counts[popped] -= 1
                    if popped == opener:
                        break
                if not stack:
                    close_idx = pos
                    break
            quote_allowed = False
        elif not ch.isspace():
            quote_allowed = False
        pos += 1

    if close_idx == -1:
        return node_id, None

    inner = part[idx + 1 : close_idx]
    if _is_full_span_bracket_pair(inner):
        inner = inner[1:-1]
    cleaned = _clean_mermaid_label(inner)
    return node_id, (cleaned or None)


def _parse_mermaid_chart(
    mermaid: str,
) -> tuple[tuple[str, ...], tuple[tuple[str, str, str], ...]]:
    """Best-effort deterministic O(N) flowchart node/edge extraction (labels only)."""
    if not isinstance(mermaid, str) or not mermaid or len(mermaid) > _MERMAID_MAX_INPUT_CHARS:
        return (), ()
    labels: dict[str, str] = {}
    order: list[str] = []
    seen: set[str] = set()
    raw_edges: list[tuple[str, str, str]] = []

    def register(node_id: str, label: str | None = None) -> str | None:
        if node_id not in seen:
            if len(order) >= _MERMAID_MAX_NODES:
                return None
            seen.add(node_id)
            order.append(node_id)
        if label:
            labels[node_id] = label
        return node_id

    for line in _join_mermaid_multiline_statements(mermaid):
        segments, edge_labels = _split_mermaid_top_level_arrows(line)
        if not edge_labels:
            for part in _split_mermaid_amp_group(segments[0]):
                parsed = _parse_mermaid_node_token(part)
                if parsed is not None:
                    register(parsed[0], parsed[1])
            continue

        segment_node_ids: list[list[str]] = []
        for segment in segments:
            ids_in_seg: list[str] = []
            for part in _split_mermaid_amp_group(segment):
                parsed = _parse_mermaid_node_token(part)
                if parsed is not None:
                    reg = register(parsed[0], parsed[1])
                    if reg is not None:
                        ids_in_seg.append(reg)
            segment_node_ids.append(ids_in_seg)

        for seg_idx, edge_label in enumerate(edge_labels):
            if len(raw_edges) >= _MERMAID_MAX_EDGES:
                break
            emitted = 0
            for src in segment_node_ids[seg_idx]:
                for dst in segment_node_ids[seg_idx + 1]:
                    if (
                        emitted >= _MERMAID_MAX_EDGES_PER_HOP
                        or len(raw_edges) >= _MERMAID_MAX_EDGES
                    ):
                        break
                    raw_edges.append((src, edge_label, dst))
                    emitted += 1
                if (
                    emitted >= _MERMAID_MAX_EDGES_PER_HOP
                    or len(raw_edges) >= _MERMAID_MAX_EDGES
                ):
                    break

    nodes = tuple(labels.get(node_id, node_id) for node_id in order)
    edges = tuple(
        (labels.get(src, src), edge_label, labels.get(dst, dst))
        for src, edge_label, dst in raw_edges
    )
    return nodes, edges


def _as_strict_sequence(value: Any, field_name: str) -> Sequence[Any]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Sequence):
        raise ValueError(f"{field_name} must be a sequence, not {type(value).__name__}")
    return value


def _validate_chart_structure(structure: Any) -> Any:
    if structure is None:
        return None
    if isinstance(structure, Mapping):
        return structure
    if isinstance(structure, (str, bytes, bytearray, int, float, bool, Sequence)):
        raise ValueError(
            f"chart structure must be a mapping or chart object, not {type(structure).__name__}"
        )
    if not any(
        hasattr(structure, attr)
        for attr in ("chart_nodes", "chart_edges", "chart_series_labels")
    ):
        raise ValueError("chart structure object lacks chart_* attributes")
    return structure


def _validate_structures_map(
    structures: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    if structures is None:
        return {}
    if not isinstance(structures, Mapping):
        raise ValueError(
            f"chart_structures_by_block must be a mapping, not {type(structures).__name__}"
        )
    return structures


def _chart_fields(
    block: DocumentBlock, structures: Mapping[str, Any] | None
) -> tuple[tuple[str, ...], tuple[tuple[str, str, str], ...], tuple[str, ...]]:
    structure = _validate_chart_structure(_validate_structures_map(structures).get(block.block_id))
    nodes: tuple[str, ...] = ()
    edges: tuple[tuple[str, str, str], ...] = ()
    series: tuple[str, ...] = ()
    if structure is not None:
        raw_nodes = _as_strict_sequence(_mapping_value(structure, "chart_nodes"), "chart_nodes")
        parsed_nodes: list[str] = []
        for item in raw_nodes:
            if not isinstance(item, str):
                raise ValueError("chart_nodes entries must be str")
            parsed_nodes.append(item)
        nodes = tuple(parsed_nodes)

        raw_edges = _as_strict_sequence(_mapping_value(structure, "chart_edges"), "chart_edges")
        parsed_edges: list[tuple[str, str, str]] = []
        for edge in raw_edges:
            if (
                isinstance(edge, (str, bytes, bytearray, Mapping))
                or not isinstance(edge, Sequence)
                or len(edge) != 3
                or not all(isinstance(part, str) for part in edge)
            ):
                raise ValueError("chart_edges entries must be 3-tuples of str")
            parsed_edges.append((edge[0], edge[1], edge[2]))
        edges = tuple(parsed_edges)

        raw_series = _as_strict_sequence(
            _mapping_value(structure, "chart_series_labels"), "chart_series_labels"
        )
        parsed_series: list[str] = []
        for item in raw_series:
            if not isinstance(item, str):
                raise ValueError("chart_series_labels entries must be str")
            parsed_series.append(item)
        series = tuple(parsed_series)
    if not (nodes or edges or series) and block.mermaid_code:
        if (
            not isinstance(block.mermaid_code, str)
            or len(block.mermaid_code) > _MERMAID_MAX_INPUT_CHARS
        ):
            raise ValueError("mermaid_code must be a bounded string")
        nodes, edges = _parse_mermaid_chart(block.mermaid_code)
    return nodes, edges, series


def _preflight_mermaid_credentials(
    blocks: Sequence[DocumentBlock],
    *,
    target_block_ids: Sequence[str] | None,
    chart_structures_by_block: Mapping[str, Mapping[str, Any]] | None,
    job_id: str,
    privacy_config: PrivacyConfig | None,
) -> H7ProjectionBundle | None:
    """Scan bounded raw mermaid_code before parsing so caps/directives never hide credentials."""
    structures_map = _validate_structures_map(chart_structures_by_block)
    target_set = set(target_block_ids) if target_block_ids is not None else None
    detector = CompositeSemanticDetector()
    context = (
        _semantic_context_from_config(privacy_config)
        if privacy_config is not None
        else SemanticDetectionContext()
    )
    checker = Pseudonymizer(job_id=job_id, scope="job", reversible=False)
    for block in blocks:
        if block.block_type != BlockType.FIGURE:
            continue
        if target_set is not None and block.block_id not in target_set:
            continue
        override = _validate_chart_structure(structures_map.get(block.block_id))
        if not block.mermaid_code:
            continue
        if override is not None and any(
            _mapping_value(override, key)
            for key in ("chart_nodes", "chart_edges", "chart_series_labels")
        ):
            continue
        if (
            not isinstance(block.mermaid_code, str)
            or len(block.mermaid_code) > _MERMAID_MAX_INPUT_CHARS
        ):
            raise ValueError("mermaid_code must be a bounded string")
        try:
            found = detector.detect_text_findings(
                block.mermaid_code,
                source=SourceRef(job_id=job_id, source_id=block.block_id),
                context=context,
            )
            checker.pseudonymize_text(block.mermaid_code, found, preserve_syntax=True)
        except PrivacyPolicyError as exc:
            return _h7_failure(exc.decision or PrivacyDecision.BLOCK, exc.reason_codes)
    return None


def _sanitize_projected_blocks(
    projected: Sequence[ProjectedTaskBlock],
    *,
    job_id: str,
    privacy_config: PrivacyConfig | None,
    pseudonymizer: Pseudonymizer | None,
) -> tuple[list[ProjectedTaskBlock], list[PrivacyFinding]] | H7ProjectionBundle:
    """Pseudonymize H7 text/symbol payloads and fail closed on credential bodies."""
    detector = CompositeSemanticDetector()
    context = (
        _semantic_context_from_config(privacy_config)
        if privacy_config is not None
        else SemanticDetectionContext()
    )
    active = pseudonymizer
    if active is None:
        active = Pseudonymizer(job_id=job_id, scope="job", reversible=False)
    findings: list[PrivacyFinding] = []
    sanitized: list[ProjectedTaskBlock] = []

    def clean(value: str, block_id: str) -> str:
        if not value:
            return value
        found = detector.detect_text_findings(
            value,
            source=SourceRef(job_id=job_id, source_id=block_id),
            context=context,
        )
        findings.extend(found)
        return active.pseudonymize_text(value, found, preserve_syntax=True)

    try:
        for block in projected:
            text = clean(block.text, block.block_id)
            symbols: dict[str, str] = {}
            for key, value in block.symbol_definitions.items():
                symbols[clean(key, block.block_id)] = clean(value, block.block_id)
            chart_nodes = tuple(
                clean(node, block.block_id) for node in block.chart_nodes
            )
            chart_edges = tuple(
                tuple(clean(item, block.block_id) for item in edge)
                for edge in block.chart_edges
            )
            chart_series_labels = tuple(
                clean(label, block.block_id) for label in block.chart_series_labels
            )
            sanitized.append(
                block.model_copy(
                    update={
                        "text": text,
                        "symbol_definitions": symbols,
                        "chart_nodes": chart_nodes,
                        "chart_edges": chart_edges,
                        "chart_series_labels": chart_series_labels,
                    }
                )
            )
    except PrivacyPolicyError as exc:
        return _h7_failure(exc.decision or PrivacyDecision.BLOCK, exc.reason_codes)
    return sanitized, findings


def _cross_page_floor(
    projected: Sequence[ProjectedTaskBlock],
    findings: Sequence[PrivacyFinding],
    *,
    job_id: str,
    policy_fingerprint: str,
) -> H7ProjectionBundle | None:
    def combined_text(block: ProjectedTaskBlock) -> str:
        parts = [block.text, *block.table_headers]
        parts.extend(cell for row in block.table_rows for cell in row)
        parts.extend(block.symbol_definitions)
        parts.extend(block.symbol_definitions.values())
        parts.extend(block.chart_nodes)
        parts.extend(item for edge in block.chart_edges for item in edge)
        parts.extend(block.chart_series_labels)
        return "\n".join(part for part in parts if part)

    blocks = [
        DocumentBlock(
            block_id=block.block_id,
            block_type=block.block_type,
            text=combined_text(block),
        )
        for block in projected
    ]
    digest = hashlib.sha256(
        "\n".join(block.text for block in blocks).encode("utf-8")
    ).hexdigest()
    report = analyze_cross_page_risk(
        blocks,
        findings,
        policy_fingerprint=policy_fingerprint,
        artifact_sha256=digest,
        job_id=job_id,
    )
    if report.decision == PrivacyDecision.ALLOW:
        return None
    return _h7_failure(report.decision, report.reason_codes)


def _h7_gate_failure(
    processing_profile: ProcessingProfile,
    source_classification: SourceClassification,
    h6_decision_floor: PrivacyDecision,
) -> H7ProjectionBundle | None:
    if processing_profile not in {
        ProcessingProfile.STRUCTURED_ONLY,
        ProcessingProfile.TASK_MINIMAL,
    }:
        return _h7_failure(
            PrivacyDecision.BLOCK,
            (
                ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE,
                ReasonCode.PROFILE_DOWNGRADE_FORBIDDEN,
            ),
        )
    restricted = {
        SourceClassification.PROTECTED_THIRD_PARTY,
        SourceClassification.SECRET_BODY,
        SourceClassification.UNKNOWN,
    }
    if h6_decision_floor == PrivacyDecision.ALLOW and source_classification not in restricted:
        return None
    codes: list[ReasonCode] = []
    if h6_decision_floor == PrivacyDecision.BLOCK:
        codes.append(ReasonCode.PROTECTED_MARK)
    if source_classification == SourceClassification.SECRET_BODY:
        codes.append(ReasonCode.SECRET_BODY)
    elif source_classification == SourceClassification.PROTECTED_THIRD_PARTY:
        codes.append(ReasonCode.PROTECTED_MARK)
    elif source_classification == SourceClassification.UNKNOWN:
        codes.append(ReasonCode.SOURCE_CLASSIFICATION_UNKNOWN)
    if not codes:
        codes.append(ReasonCode.PROTECTED_MARK)
    decision = (
        PrivacyDecision.BLOCK
        if source_classification
        in {SourceClassification.SECRET_BODY, SourceClassification.PROTECTED_THIRD_PARTY}
        or h6_decision_floor == PrivacyDecision.BLOCK
        else PrivacyDecision.LOCAL_ONLY
    )
    return _h7_failure(decision, codes)


def _select_h7_blocks(
    blocks: Sequence[DocumentBlock],
    *,
    task_kind: TaskKind,
    budget: TaskRequestBudget,
    target_block_ids: Sequence[str] | None,
    context_neighbor_ids: Sequence[str] | None,
    symbol_definitions_by_block: Mapping[str, Mapping[str, str]] | None = None,
    chart_structures_by_block: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[
    list[ProjectedTaskBlock],
    dict[str, str],
    tuple[str, ...],
    list[ExcludedFieldRecord],
    list[str],
]:
    by_id = {block.block_id: block for block in blocks if block.block_id}
    neighbor_set = set(context_neighbor_ids or ())
    if target_block_ids is None:
        primary_ids = [bid for bid in by_id if bid not in neighbor_set]
    else:
        primary_ids = [str(bid) for bid in target_block_ids]
    ordered_neighbors = [str(bid) for bid in (context_neighbor_ids or ())]
    excluded: list[ExcludedFieldRecord] = []
    projected: list[ProjectedTaskBlock] = []
    digests: dict[str, str] = {}
    permitted: list[str] = []
    included_neighbors: list[str] = []

    for block_id in primary_ids:
        if block_id in digests:
            continue
        block = by_id.get(block_id)
        if block is None:
            excluded.append(
                ExcludedFieldRecord(block_id, "block", ReasonCode.PAYLOAD_MISMATCH)
            )
            continue
        baseline = block
        if not _h7_primary_allowed(task_kind, block.block_type):
            _record_stripped_fields(block, excluded)
            excluded.append(
                ExcludedFieldRecord(
                    block.block_id,
                    "block",
                    ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE
                    if block.block_type == BlockType.FIGURE
                    else ReasonCode.PAYLOAD_MISMATCH,
                )
            )
            continue
        _record_stripped_fields(block, excluded)
        symbols: Mapping[str, str] = {}
        chart_nodes: tuple[str, ...] = ()
        chart_edges: tuple[tuple[str, str, str], ...] = ()
        chart_series: tuple[str, ...] = ()
        if task_kind == TaskKind.EQUATION_EXPLAIN:
            symbols = (symbol_definitions_by_block or {}).get(block.block_id, {})
        if task_kind == TaskKind.CHART_REBUILD:
            chart_nodes, chart_edges, chart_series = _chart_fields(
                block, chart_structures_by_block
            )
            if not (chart_nodes or chart_edges or chart_series):
                excluded.append(
                    ExcludedFieldRecord(
                        block.block_id, "chart", ReasonCode.UNSUPPORTED_FORMAT
                    )
                )
                continue
            if "data:image/" in block.text.lower():
                excluded.append(
                    ExcludedFieldRecord(
                        block.block_id, "text", ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE
                    )
                )
                block = block.model_copy(update={"text": ""})
        projected_block = _project_task_block(
            block,
            is_context_neighbor=False,
            symbol_definitions=symbols,
            chart_nodes=chart_nodes,
            chart_edges=chart_edges,
            chart_series_labels=chart_series,
        )
        projected.append(projected_block)
        digests[block.block_id] = compute_baseline_block_digest(baseline)
        permitted.extend(_permitted_refs_for(projected_block))

    for block_id in ordered_neighbors:
        if task_kind == TaskKind.SUMMARIZE_TRANSLATE:
            excluded.append(
                ExcludedFieldRecord(block_id, "block", ReasonCode.PAYLOAD_MISMATCH)
            )
            continue
        if block_id in digests:
            # Primary target wins; never emit the same block twice.
            continue
        block = by_id.get(block_id)
        if block is None:
            excluded.append(
                ExcludedFieldRecord(block_id, "block", ReasonCode.PAYLOAD_MISMATCH)
            )
            continue
        if len(included_neighbors) >= budget.max_context_neighbor_blocks:
            excluded.append(
                ExcludedFieldRecord(block_id, "block", ReasonCode.CONTENT_LOSS)
            )
            continue
        if block.block_type not in {
            BlockType.HEADING,
            BlockType.PARAGRAPH,
            BlockType.LIST,
            BlockType.CODE,
        } or block.table_headers or block.table_rows:
            excluded.append(
                ExcludedFieldRecord(block_id, "block", ReasonCode.PAYLOAD_MISMATCH)
            )
            continue
        _record_stripped_fields(block, excluded)
        projected_block = _project_task_block(block, is_context_neighbor=True)
        projected.append(projected_block)
        included_neighbors.append(block_id)
        permitted.extend(_permitted_refs_for(projected_block))

    return (
        projected,
        digests,
        tuple(dict.fromkeys(permitted)),
        excluded,
        included_neighbors,
    )


def build_h7_task_projection(
    blocks: Sequence[DocumentBlock],
    *,
    processing_profile: ProcessingProfile,
    task_kind: TaskKind,
    job_id: str,
    task_id: str,
    model_id: str,
    destination_id: str,
    source_authorization_ref: str,
    source_classification: SourceClassification,
    h6_decision_floor: PrivacyDecision,
    policy_fingerprint: str,
    validator_profile: str,
    expiry_utc: str,
    budget: TaskRequestBudget | None = None,
    system_prompt: str = DEFAULT_H7_SYSTEM_PROMPT,
    target_block_ids: Sequence[str] | None = None,
    context_neighbor_ids: Sequence[str] | None = None,
    purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
    target_language: str | None = None,
    symbol_definitions_by_block: Mapping[str, Mapping[str, str]] | None = None,
    chart_structures_by_block: Mapping[str, Mapping[str, Any]] | None = None,
    privacy_config: PrivacyConfig | None = None,
    pseudonymizer: Pseudonymizer | None = None,
) -> H7ProjectionBundle:
    """Build a zero-media H7 B/C task projection and positive-allowlist wire envelope."""
    failure = _h7_gate_failure(
        processing_profile, source_classification, h6_decision_floor
    )
    if failure is not None:
        return failure
    effective_budget = budget or TaskRequestBudget()
    try:
        if task_kind == TaskKind.CHART_REBUILD and (
            privacy_config is not None or pseudonymizer is not None
        ):
            raw_mermaid_failure = _preflight_mermaid_credentials(
                blocks,
                target_block_ids=target_block_ids,
                chart_structures_by_block=chart_structures_by_block,
                job_id=job_id,
                privacy_config=privacy_config,
            )
            if raw_mermaid_failure is not None:
                return raw_mermaid_failure
        projected, digests, permitted, excluded, included_neighbors = _select_h7_blocks(
            blocks,
            task_kind=task_kind,
            budget=effective_budget,
            target_block_ids=target_block_ids,
            context_neighbor_ids=context_neighbor_ids,
            symbol_definitions_by_block=symbol_definitions_by_block,
            chart_structures_by_block=chart_structures_by_block,
        )
    except (ValueError, TypeError, AttributeError):
        return _h7_failure(
            PrivacyDecision.BLOCK,
            (ReasonCode.PAYLOAD_MISMATCH,),
        )
    if not projected:
        if task_kind == TaskKind.CHART_REBUILD and any(
            record.reason_code == ReasonCode.UNSUPPORTED_FORMAT for record in excluded
        ):
            return _h7_failure(
                PrivacyDecision.LOCAL_ONLY,
                (ReasonCode.UNSUPPORTED_FORMAT, ReasonCode.CONTENT_LOSS),
                excluded=excluded,
            )
        return _h7_failure(
            PrivacyDecision.BLOCK, (ReasonCode.CONTENT_LOSS,), excluded=excluded
        )
    if privacy_config is not None or pseudonymizer is not None:
        sanitized = _sanitize_projected_blocks(
            projected,
            job_id=job_id,
            privacy_config=privacy_config,
            pseudonymizer=pseudonymizer,
        )
        if isinstance(sanitized, H7ProjectionBundle):
            return sanitized
        projected, findings = sanitized
        floor_failure = _cross_page_floor(
            projected,
            findings,
            job_id=job_id,
            policy_fingerprint=policy_fingerprint,
        )
        if floor_failure is not None:
            return floor_failure
    if len(projected) > effective_budget.max_blocks_per_request:
        return _h7_failure(
            PrivacyDecision.BLOCK,
            (ReasonCode.DISCLOSURE_BUDGET_EXCEEDED,),
            excluded=excluded,
        )
    char_count = _projected_char_count(projected) + len(target_language or "")
    tokens_est = (char_count + 3) // 4
    if (
        char_count > effective_budget.max_total_chars
        or tokens_est > effective_budget.max_total_tokens_est
    ):
        return _h7_failure(
            PrivacyDecision.BLOCK,
            (ReasonCode.DISCLOSURE_BUDGET_EXCEEDED,),
            excluded=excluded,
        )
    try:
        content = StructuredTaskContent(
            task_id=task_id,
            task_kind=task_kind,
            target_language=target_language,
            blocks=tuple(projected),
        )
        envelope = OpenAIStructuredWireEnvelopeAllowlist(
            model=model_id,
            messages=(
                OpenAIStructuredMessageAllowlist(role="system", content=system_prompt),
                OpenAIStructuredMessageAllowlist(
                    role="user", content=content.model_dump_json()
                ),
            ),
            temperature=0.0,
            response_format=OpenAIStructuredResponseFormatAllowlist(type="json_object"),
        )
    except ValueError:
        return _h7_failure(
            PrivacyDecision.BLOCK,
            (ReasonCode.PAYLOAD_MISMATCH,),
            excluded=excluded,
        )
    plan = LocalTaskProjectionPlan(
        plan_id=task_id,
        job_id=job_id,
        source_authorization_ref=source_authorization_ref,
        source_classification=source_classification,
        h6_decision_floor=h6_decision_floor,
        policy_fingerprint=policy_fingerprint,
        processing_profile=processing_profile,
        purpose=purpose,
        task_kind=task_kind,
        destination_id=destination_id,
        model_id=model_id,
        permitted_field_refs=tuple(dict.fromkeys(permitted)),
        baseline_block_digests=digests,
        request_budget=effective_budget,
        cumulative_disclosure_ref=f"{job_id}:{task_id}",
        validator_profile=validator_profile,
        expiry_utc=expiry_utc,
        excluded_refs_and_reasons=tuple(excluded),
        approved_context_block_ids=tuple(included_neighbors),
    )
    return H7ProjectionBundle(
        decision=PrivacyDecision.ALLOW,
        reason_codes=(),
        plan=plan,
        content=content,
        wire_envelope=envelope,
        wire_body_bytes=envelope.model_dump_json().encode("utf-8"),
        excluded_refs_and_reasons=tuple(excluded),
    )


def _cue_time(cue: Any, name: str) -> float:
    value = getattr(cue, name, None)
    if value is None and isinstance(cue, Mapping):
        value = cue.get(name)
    if value is None:
        return 0.0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _cue_text(cue: Any) -> str:
    value = getattr(cue, "text", None)
    if value is None and isinstance(cue, Mapping):
        value = cue.get("text")
    return str(value or "")


def _asr_blocks(cues: Sequence[Any]) -> list[DocumentBlock]:
    return [
        DocumentBlock(
            block_id=f"asr_{index:04d}",
            block_type=BlockType.PARAGRAPH,
            text=_cue_text(cue),
            provenance=ProvenanceRef(
                frame_ids=[],
                timestamp_start=_cue_time(cue, "start_sec"),
                timestamp_end=_cue_time(cue, "end_sec"),
            ),
        )
        for index, cue in enumerate(cues)
    ]


def build_h7_asr_projection(
    *,
    processing_profile: ProcessingProfile,
    task_kind: TaskKind = TaskKind.SUMMARIZE_TRANSLATE,
    job_id: str,
    task_id: str,
    model_id: str,
    destination_id: str,
    source_authorization_ref: str,
    source_classification: SourceClassification,
    h6_decision_floor: PrivacyDecision,
    policy_fingerprint: str,
    validator_profile: str,
    expiry_utc: str,
    cues: Sequence[Any] | None = None,
    audio_result: LocalAudioSanitizationResult | SubtitleSanitizationResult | None = None,
    privacy_config: PrivacyConfig | None = None,
    authorization: AuthorizationRecord | None = None,
    pseudonymizer: Pseudonymizer | None = None,
    budget: TaskRequestBudget | None = None,
    target_language: str | None = None,
    purpose: RequestPurpose = RequestPurpose.AUDIO_ASR,
    system_prompt: str = DEFAULT_H7_SYSTEM_PROMPT,
    target_block_ids: Sequence[str] | None = None,
    context_neighbor_ids: Sequence[str] | None = None,
) -> H7ProjectionBundle:
    """Project local ASR/subtitle cues into a zero-audio H7 B/C task envelope.

    Raw audio is never eligible for upload here: the function accepts only
    locally-produced cues, keeps timestamps in local provenance, and returns an
    empty wire body on every fail-closed path.
    """
    config = privacy_config or PrivacyConfig.strict_default()
    if (
        processing_profile == ProcessingProfile.LOCAL_ONLY
        or config.effective_processing_profile == ProcessingProfile.LOCAL_ONLY
        or config.mode == PrivacyMode.OFFLINE
    ):
        return _h7_failure(
            PrivacyDecision.LOCAL_ONLY,
            (
                ReasonCode.OFFLINE_MODE
                if config.mode == PrivacyMode.OFFLINE
                else ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE,
            ),
        )
    if isinstance(audio_result, LocalAudioSanitizationResult):
        if audio_result.support_status != SupportStatus.SUPPORTED:
            return _h7_failure(
                PrivacyDecision.LOCAL_ONLY, (ReasonCode.DETECTOR_UNAVAILABLE,)
            )
        sanitized = audio_result.result
    elif isinstance(audio_result, SubtitleSanitizationResult):
        sanitized = audio_result
    else:
        if cues is None:
            return _h7_failure(
                PrivacyDecision.LOCAL_ONLY, (ReasonCode.DETECTOR_UNAVAILABLE,)
            )
        sanitized = sanitize_subtitle_cues(
            cues,
            privacy_config=config,
            job_id=job_id,
            source_id=task_id,
            source_classification=source_classification,
            authorization=authorization,
            pseudonymizer=pseudonymizer,
        )
    if sanitized.decision != PrivacyDecision.ALLOW:
        return _h7_failure(sanitized.decision, sanitized.reason_codes)

    blocks = _asr_blocks(sanitized.cues)
    if not blocks:
        return _h7_failure(
            PrivacyDecision.LOCAL_ONLY, (ReasonCode.CONTENT_LOSS,)
        )
    floor_failure = _cross_page_floor(
        [
            ProjectedTaskBlock(
                block_id=block.block_id,
                block_type=block.block_type,
                text=block.text,
            )
            for block in blocks
        ],
        sanitized.findings,
        job_id=job_id,
        policy_fingerprint=policy_fingerprint,
    )
    if floor_failure is not None:
        return floor_failure
    return build_h7_task_projection(
        blocks,
        processing_profile=processing_profile,
        task_kind=task_kind,
        job_id=job_id,
        task_id=task_id,
        model_id=model_id,
        destination_id=destination_id,
        source_authorization_ref=source_authorization_ref,
        source_classification=source_classification,
        h6_decision_floor=h6_decision_floor,
        policy_fingerprint=policy_fingerprint,
        validator_profile=validator_profile,
        expiry_utc=expiry_utc,
        budget=budget,
        system_prompt=system_prompt,
        target_block_ids=target_block_ids,
        context_neighbor_ids=context_neighbor_ids,
        purpose=purpose,
        target_language=target_language,
        privacy_config=config,
        pseudonymizer=pseudonymizer,
    )


__all__ = [
    "FigureCropCandidate",
    "H7ProjectionBundle",
    "build_h7_asr_projection",
    "build_h7_task_projection",
    "build_structured_outbound_payload",
    "build_structured_projection",
    "compute_baseline_block_digest",
]
