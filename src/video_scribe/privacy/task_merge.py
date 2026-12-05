"""Safe local merge of untrusted H7 structured cloud proposals (H-ADR-15).

The cloud never mutates local ground truth. Every proposal is bound to a
baseline block digest, checked for destructive numeric/content edits, and
either applied, rejected, or surfaced for human review. Model-derived output
is retained only as an annotation.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from video_scribe.privacy.models import LocalTaskProjectionPlan
from video_scribe.privacy.projection import compute_baseline_block_digest
from video_scribe.privacy.pseudonymizer import validate_cloud_placeholders
from video_scribe.schemas.document_ir import BlockType, DocumentBlock, MergedDocument
from video_scribe.schemas.privacy import (
    PrivacyDecision,
    ProposedBlockChange,
    ReasonCode,
    StructuredTaskResult,
)

MergeStatus = Literal["accepted", "rejected", "review_required"]

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:https?|file)://"),
    re.compile(r"(?i)<\s*/?\s*(?:script|iframe|object|embed)\b"),
    re.compile(r"(?i)\bjavascript\s*:"),
    re.compile(r"(?i)\bautoopen\b|\bsub\s+process\b|\bshell\s*\("),
)
_NUMERIC_UNIT = (
    r"(?:%|ms|us|µs|ns|s|bps|kbps|mbps|gbps|KiB|MiB|GiB|KB|MB|GB|TB|"
    r"km|cm|mm|°C|°F|Hz|kHz|MHz|GHz)"
)
_NUMERIC_CURRENCY = r"(?:[$€£¥]|USD|EUR|CNY|GBP|JPY)"
_NUMERIC_NUMBER = r"\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?"
_NUMERIC_RE = re.compile(
    rf"(?<![\w.])(?:"
    rf"\(\s*(?P<p_sign>[+-])?\s*(?P<p_cur>{_NUMERIC_CURRENCY})?\s*"
    rf"(?P<p_sign2>[+-])?\s*(?P<p_num>{_NUMERIC_NUMBER})"
    rf"\s*(?P<p_suffix>{_NUMERIC_UNIT}|{_NUMERIC_CURRENCY})?\s*\)"
    rf"|"
    rf"(?P<sign>[+-])?\s*(?P<cur>{_NUMERIC_CURRENCY})?\s*"
    rf"(?P<sign2>[+-])?\s*(?P<num>{_NUMERIC_NUMBER})"
    rf"(?:\s*(?P<unit>{_NUMERIC_UNIT}))?"
    rf"(?:\s*(?P<code>{_NUMERIC_CURRENCY}))?"
    rf")(?![\w])",
    re.IGNORECASE,
)
_PLACEHOLDER_RE = re.compile(r"\[([A-Z][A-Z0-9_]*_\d{3,})\]")
_SYMBOL_RE = re.compile(r"\\[A-Za-z]+|==|!=|<=|>=|=>|->|<-|[+\-*/=<>^]")
_MODEL_DERIVED_KINDS = frozenset(
    {"equation_explanation", "summary_or_translation", "chart_description"}
)


@dataclass(frozen=True, slots=True)
class BlockMergeDecision:
    """Outcome for one untrusted proposed block change."""

    target_block_id: str
    change_kind: str
    status: MergeStatus
    reason: str = ""
    proposed_text: str | None = None
    proposed_heading_level: int | None = None
    proposed_table_headers: tuple[str, ...] | None = None
    proposed_table_rows: tuple[tuple[str, ...], ...] | None = None
    is_model_derived: bool = False


@dataclass(frozen=True, slots=True)
class TaskMergeReport:
    """Deterministic merge report; ``merged_blocks`` is the only applied output."""

    decision: PrivacyDecision
    task_id: str
    task_kind: str
    all_rejected: bool = False
    accepted_changes: tuple[BlockMergeDecision, ...] = ()
    rejected_changes: tuple[BlockMergeDecision, ...] = ()
    review_required_changes: tuple[BlockMergeDecision, ...] = ()
    model_derived_annotations: tuple[BlockMergeDecision, ...] = ()
    merged_blocks: tuple[DocumentBlock, ...] = ()
    uncertainties: tuple[object, ...] = ()
    reason_codes: tuple[ReasonCode, ...] = ()


def _block_text(block: DocumentBlock) -> str:
    parts = [block.text]
    parts.extend(block.table_headers)
    for row in block.table_rows:
        parts.extend(row)
    if block.heading_numbering:
        parts.append(block.heading_numbering)
    if block.mermaid_code:
        parts.append(block.mermaid_code)
    return "\n".join(part for part in parts if part)


def _proposal_text(change: ProposedBlockChange) -> str:
    parts: list[str] = []
    if change.proposed_text:
        parts.append(change.proposed_text)
    if change.proposed_table_headers:
        parts.extend(change.proposed_table_headers)
    if change.proposed_table_rows:
        for row in change.proposed_table_rows:
            parts.extend(row)
    return "\n".join(parts)


def _has_injection(text: str) -> bool:
    return any(pattern.search(text) for pattern in _INJECTION_PATTERNS)


def _normalize_numeric(token: str) -> str:
    return re.sub(r"[\s,]", "", token).lower()


def _numeric_token(match: re.Match[str]) -> str:
    groups = match.groupdict()
    if groups["p_num"] is not None:
        sign = groups["p_sign"] or groups["p_sign2"]
        normalized_sign = "+" if sign == "+" else "-"
        value = groups["p_num"]
        currency = groups["p_cur"] or ""
        suffix = groups["p_suffix"] or ""
        return _normalize_numeric(
            f"{normalized_sign}{currency}{value}{suffix}"
        )
    sign = groups["sign"] or groups["sign2"]
    normalized_sign = "" if sign in (None, "+") else "-"
    currency = groups["cur"] or groups["code"] or ""
    unit = groups["unit"] or ""
    return _normalize_numeric(
        f"{normalized_sign}{currency}{groups['num']}{unit}"
    )


def _numeric_tokens(text: str) -> tuple[str, ...]:
    return tuple(sorted(_numeric_token(match) for match in _NUMERIC_RE.finditer(text)))


def _symbol_tokens(text: str) -> tuple[str, ...]:
    return tuple(sorted(_SYMBOL_RE.findall(text)))


def _structured_table_text(block: DocumentBlock) -> str:
    parts = list(block.table_headers)
    for row in block.table_rows:
        parts.extend(row)
    return "\n".join(part for part in parts if part)


def _baseline_numeric_text(block: DocumentBlock) -> str:
    if block.block_type == BlockType.TABLE and (
        block.table_headers or block.table_rows
    ):
        return _structured_table_text(block)
    return block.text


def _derived_placeholders(text: str) -> dict[str, str]:
    return {
        f"[{match.group(1)}]": f"[{match.group(1)}]"
        for match in _PLACEHOLDER_RE.finditer(text)
    }


def _placeholders_in(text: str, expected: Mapping[str, str]) -> set[str]:
    known = set(expected)
    return {token for token in known if token in text}


def _placeholders_valid(
    baseline_text: str,
    proposed_text: str,
    expected: Mapping[str, str],
) -> bool:
    required = _placeholders_in(baseline_text, expected)
    known = set(expected)
    document = MergedDocument(
        job_id="merge",
        source_video="baseline",
        blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text=proposed_text)],
    )
    report = validate_cloud_placeholders(
        document,
        known,
        expected_placeholders=required,
    )
    return report.valid


def _decision(
    change: ProposedBlockChange,
    *,
    status: MergeStatus,
    reason: str,
) -> BlockMergeDecision:
    return BlockMergeDecision(
        target_block_id=change.target_block_id,
        change_kind=change.change_kind,
        status=status,
        reason=reason,
        proposed_text=change.proposed_text,
        proposed_heading_level=change.proposed_heading_level,
        proposed_table_headers=change.proposed_table_headers,
        proposed_table_rows=change.proposed_table_rows,
        is_model_derived=change.is_model_derived,
    )


def _apply_change(block: DocumentBlock, change: ProposedBlockChange) -> DocumentBlock:
    update: dict[str, object] = {}
    if change.change_kind == "layout_normalize":
        if change.proposed_text is not None:
            update["text"] = change.proposed_text
        if change.proposed_heading_level is not None:
            update["heading_level"] = change.proposed_heading_level
    elif change.change_kind == "ocr_text_suggestion":
        if change.proposed_text is not None:
            update["text"] = change.proposed_text
    elif change.change_kind == "summary_or_translation":
        if change.proposed_text is not None:
            update["text"] = change.proposed_text
    elif change.change_kind == "table_structure_fix":
        # ``proposed_text`` must never bypass the structured table-cell checks.
        if change.proposed_table_headers is not None:
            update["table_headers"] = list(change.proposed_table_headers)
        if change.proposed_table_rows is not None:
            update["table_rows"] = [list(row) for row in change.proposed_table_rows]
    if not update:
        return block
    return block.model_copy(update=update)


def _changed_fields(change: ProposedBlockChange) -> set[str]:
    fields: set[str] = set()
    if change.change_kind == "table_structure_fix":
        fields.add("table")
    elif change.change_kind == "equation_explanation":
        fields.add("equation")
    elif change.change_kind == "chart_description":
        fields.add("chart")
    else:
        if change.proposed_text is not None:
            fields.add("text")
    if change.proposed_heading_level is not None:
        fields.add("heading")
    return fields


def _fields_permitted(
    plan: LocalTaskProjectionPlan,
    change: ProposedBlockChange,
) -> bool:
    if not plan.permitted_field_refs:
        return True
    permitted = set(plan.permitted_field_refs)
    return all(
        f"{change.target_block_id}:{field}" in permitted
        for field in _changed_fields(change)
    )


def merge_structured_task_result(
    baseline_blocks: Sequence[DocumentBlock],
    plan: LocalTaskProjectionPlan,
    result: StructuredTaskResult,
    *,
    expected_placeholders: Mapping[str, str] | None = None,
) -> TaskMergeReport:
    """Fail-closed merge of an untrusted cloud result against the local baseline."""
    rejected: list[BlockMergeDecision] = []
    review: list[BlockMergeDecision] = []
    accepted: list[BlockMergeDecision] = []
    annotations: list[BlockMergeDecision] = []

    if result.task_id != plan.plan_id or result.task_kind != plan.task_kind:
        decisions = tuple(
            _decision(change, status="rejected", reason="task_scope_mismatch")
            for change in result.proposed_changes
        )
        return TaskMergeReport(
            decision=PrivacyDecision.BLOCK,
            task_id=result.task_id,
            task_kind=result.task_kind.value,
            all_rejected=True,
            rejected_changes=decisions,
            merged_blocks=tuple(baseline_blocks),
            uncertainties=result.uncertainties,
            reason_codes=(ReasonCode.UNTRUSTED_RESPONSE_REJECTED,),
        )

    by_id = {block.block_id: block for block in baseline_blocks}
    merged = list(baseline_blocks)
    positions = {block.block_id: index for index, block in enumerate(baseline_blocks)}
    if expected_placeholders is None:
        derived: dict[str, str] = {}
        for block in baseline_blocks:
            derived.update(_derived_placeholders(_block_text(block)))
        expected = derived
    else:
        expected = dict(expected_placeholders)

    uncertainty_untrusted = False
    for uncertainty in result.uncertainties:
        reason_text = str(getattr(uncertainty, "reason", "") or "")
        if _has_injection(reason_text) or not _placeholders_valid(
            "", reason_text, expected
        ):
            uncertainty_untrusted = True

    for change in result.proposed_changes:
        baseline = by_id.get(change.target_block_id)
        if baseline is None:
            rejected.append(_decision(change, status="rejected", reason="unknown_block"))
            continue
        if plan.baseline_block_digests.get(change.target_block_id) != (
            change.expected_baseline_sha256
        ) or compute_baseline_block_digest(baseline) != change.expected_baseline_sha256:
            rejected.append(_decision(change, status="rejected", reason="stale_baseline"))
            continue
        if (
            change.change_kind in _MODEL_DERIVED_KINDS
            and not change.is_model_derived
        ):
            rejected.append(
                _decision(
                    change,
                    status="rejected",
                    reason="model_derived_required",
                )
            )
            continue
        if _has_injection(change.rationale):
            rejected.append(
                _decision(change, status="rejected", reason="injection_detected")
            )
            continue
        if not _placeholders_valid("", change.rationale, expected):
            rejected.append(
                _decision(change, status="rejected", reason="placeholder_integrity")
            )
            continue
        if change.proposed_heading_level is not None and (
            baseline.block_type != BlockType.HEADING
        ):
            rejected.append(
                _decision(
                    change,
                    status="rejected",
                    reason="heading_level_not_applicable",
                )
            )
            continue
        if not _fields_permitted(plan, change):
            rejected.append(
                _decision(change, status="rejected", reason="field_not_permitted")
            )
            continue
        if change.change_kind == "table_structure_fix" and (
            change.proposed_text or ""
        ).strip():
            rejected.append(
                _decision(
                    change,
                    status="rejected",
                    reason="proposed_text_not_applicable",
                )
            )
            continue
        proposal_text = _proposal_text(change)
        if _has_injection(proposal_text):
            rejected.append(
                _decision(change, status="rejected", reason="injection_detected")
            )
            continue
        baseline_text = _block_text(baseline)
        if change.is_model_derived:
            if not _placeholders_valid(baseline_text, proposal_text, expected):
                rejected.append(
                    _decision(
                        change, status="rejected", reason="placeholder_integrity"
                    )
                )
                continue
            annotations.append(
                _decision(change, status="accepted", reason="model_derived_annotation")
            )
            continue

        updated = _apply_change(baseline, change)
        if updated is baseline:
            rejected.append(_decision(change, status="rejected", reason="empty_change"))
            continue

        if change.change_kind == "table_structure_fix":
            before_check_text = _baseline_numeric_text(baseline)
            after_check_text = _structured_table_text(updated)
        else:
            before_check_text = baseline.text
            after_check_text = updated.text

        if not _placeholders_valid(before_check_text, after_check_text, expected):
            rejected.append(
                _decision(change, status="rejected", reason="placeholder_integrity")
            )
            continue

        if change.change_kind in {
            "table_structure_fix",
            "layout_normalize",
            "ocr_text_suggestion",
            "summary_or_translation",
        }:
            before = _numeric_tokens(_baseline_numeric_text(baseline))
            after = _numeric_tokens(after_check_text)
            if before != after:
                review.append(
                    _decision(
                        change,
                        status="review_required",
                        reason="unverified_numeric_change",
                    )
                )
                continue
        if change.change_kind in {
            "layout_normalize",
            "ocr_text_suggestion",
            "summary_or_translation",
        } and (baseline.block_type in {BlockType.CODE, BlockType.EQUATION}):
            before_symbols = _symbol_tokens(before_check_text)
            after_symbols = _symbol_tokens(after_check_text)
            if before_symbols != after_symbols:
                review.append(
                    _decision(
                        change,
                        status="review_required",
                        reason="unverified_symbol_change",
                    )
                )
                continue
        merged[positions[change.target_block_id]] = updated
        by_id[change.target_block_id] = updated
        accepted.append(_decision(change, status="accepted", reason="applied"))

    abstained = not result.proposed_changes and bool(result.uncertainties)
    if review or uncertainty_untrusted or abstained:
        decision = PrivacyDecision.REVIEW
    elif accepted or annotations:
        decision = PrivacyDecision.ALLOW
    else:
        decision = PrivacyDecision.BLOCK
    reasons: tuple[ReasonCode, ...] = ()
    if rejected or uncertainty_untrusted:
        reasons = (ReasonCode.UNTRUSTED_RESPONSE_REJECTED,)
    return TaskMergeReport(
        decision=decision,
        task_id=result.task_id,
        task_kind=result.task_kind.value,
        all_rejected=not accepted and not review and not annotations
        and bool(result.proposed_changes),
        accepted_changes=tuple(accepted),
        rejected_changes=tuple(rejected),
        review_required_changes=tuple(review),
        model_derived_annotations=tuple(annotations),
        merged_blocks=tuple(merged),
        uncertainties=result.uncertainties,
        reason_codes=reasons,
    )


__all__ = ["BlockMergeDecision", "TaskMergeReport", "merge_structured_task_result"]
