"""Structured minimal projection plus authorized, Z1-bound figure crop supplements."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image

from video_scribe.config import PrivacyConfig
from video_scribe.privacy._shared import tighten_decision as _tighten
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
from video_scribe.privacy.visual_detector import inspect_cropped_figure_z1
from video_scribe.recognition.prompts import build_structured_projection_prompt
from video_scribe.schemas.document_ir import BlockType, DocumentBlock, NormBBox
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    OpenAIStructuredMessageAllowlist,
    OpenAIStructuredResponseFormatAllowlist,
    OpenAIStructuredWireEnvelopeAllowlist,
    PrivacyDecision,
    PrivacyFinding,
    ProcessingProfile,
    ProjectedTaskBlock,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
    StructuredTaskContent,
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
    if block.equation_display or block.block_type == BlockType.EQUATION:
        refs.append(f"{block.block_id}:equation")
    if block.block_type == BlockType.FIGURE:
        refs.append(f"{block.block_id}:chart")
    return tuple(refs)


def _projected_char_count(blocks: Sequence[ProjectedTaskBlock]) -> int:
    total = 0
    for block in blocks:
        total += len(block.text) + len(block.heading_numbering or "")
        total += len(block.code_language or "")
        total += sum(len(cell) for cell in block.table_headers)
        total += sum(len(cell) for row in block.table_rows for cell in row)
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
        projected_block = _project_task_block(block, is_context_neighbor=False)
        projected.append(projected_block)
        digests[block.block_id] = compute_baseline_block_digest(block)
        permitted.extend(_permitted_refs_for(projected_block))

    for block_id in ordered_neighbors:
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
) -> H7ProjectionBundle:
    """Build a zero-media H7 B/C task projection and positive-allowlist wire envelope."""
    failure = _h7_gate_failure(
        processing_profile, source_classification, h6_decision_floor
    )
    if failure is not None:
        return failure
    effective_budget = budget or TaskRequestBudget()
    projected, digests, permitted, excluded, included_neighbors = _select_h7_blocks(
        blocks,
        task_kind=task_kind,
        budget=effective_budget,
        target_block_ids=target_block_ids,
        context_neighbor_ids=context_neighbor_ids,
    )
    if not projected:
        return _h7_failure(
            PrivacyDecision.BLOCK, (ReasonCode.CONTENT_LOSS,), excluded=excluded
        )
    if len(projected) > effective_budget.max_blocks_per_request:
        return _h7_failure(
            PrivacyDecision.BLOCK,
            (ReasonCode.DISCLOSURE_BUDGET_EXCEEDED,),
            excluded=excluded,
        )
    char_count = _projected_char_count(projected)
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


__all__ = [
    "FigureCropCandidate",
    "H7ProjectionBundle",
    "build_h7_task_projection",
    "build_structured_outbound_payload",
    "build_structured_projection",
    "compute_baseline_block_digest",
]
