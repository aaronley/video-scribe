"""Gold annotation schema, validation and unit normalization."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .splits import is_safe_relative_path, is_valid_hex64
from .taxonomy import SplitName, Violation

SCHEMA_VERSION = "h4a.gold/1.0"

CONFIG = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

_WHITESPACE = re.compile(r"\s+")


def _validate_bbox(value: list[float]) -> list[float]:
    if len(value) != 4:
        raise ValueError("bbox_norm must contain four coordinates")
    if any(coordinate < 0.0 or coordinate > 1.0 for coordinate in value):
        raise ValueError("bbox_norm coordinates must be within [0, 1]")
    if value[2] < value[0] or value[3] < value[1]:
        raise ValueError("bbox_norm must be ordered x0 <= x1 and y0 <= y1")
    return value


class Agreement(BaseModel):
    """Inter-annotator agreement summary."""

    model_config = CONFIG

    unit: str = Field(min_length=1)
    kappa: float = Field(ge=-1.0, le=1.0)
    bbox_iou_mean: float | None = Field(default=None, ge=0.0, le=1.0)


class Labels(BaseModel):
    """Gold-label references and annotation agreement for one item."""

    model_config = CONFIG

    gold_path: str | None = None
    gold_sha256: str | None = None
    annotators: list[str] = Field(default_factory=list)
    adjudicator: str | None = None
    agreement: Agreement | None = None
    unconfirmable_units: int = Field(default=0, ge=0)

    @field_validator("gold_sha256")
    @classmethod
    def _gold_sha_format(cls, value: str | None) -> str | None:
        if value is not None and not is_valid_hex64(value):
            raise ValueError("gold_sha256 must be a lowercase sha256 digest")
        return value


class SensitiveSpan(BaseModel):
    model_config = CONFIG

    sensitivity_class: str = Field(alias="class", min_length=1)
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    text: str


class TextBlock(BaseModel):
    model_config = CONFIG

    block_id: str = Field(alias="id", min_length=1)
    role: str = Field(min_length=1)
    bbox_norm: list[float]
    text: str
    language: str | None = None
    sensitive: list[SensitiveSpan] = Field(default_factory=list)
    unconfirmable: bool = False

    @field_validator("bbox_norm")
    @classmethod
    def _bbox(cls, value: list[float]) -> list[float]:
        return _validate_bbox(value)


class TableCell(BaseModel):
    model_config = CONFIG

    row: int = Field(ge=0)
    col: int = Field(ge=0)
    text: str
    unit: str | None = None
    sign: str | None = None


class Formula(BaseModel):
    model_config = CONFIG

    formula_id: str = Field(alias="id", min_length=1)
    latex: str = Field(min_length=1)
    cdm_ref: str | None = None


class CodeLine(BaseModel):
    model_config = CONFIG

    line_id: str = Field(alias="id", min_length=1)
    language: str = Field(min_length=1)
    text: str


class VisualBox(BaseModel):
    model_config = CONFIG

    box_id: str = Field(alias="id", min_length=1)
    class_name: str = Field(alias="class", min_length=1)
    bbox_norm: list[float]

    @field_validator("bbox_norm")
    @classmethod
    def _bbox(cls, value: list[float]) -> list[float]:
        return _validate_bbox(value)


class TaskTruth(BaseModel):
    model_config = CONFIG

    task_id: str = Field(min_length=1)
    facts: list[str] = Field(default_factory=list)
    unconfirmable: list[str] = Field(default_factory=list)


class Annotation(BaseModel):
    model_config = CONFIG

    annotators: list[str] = Field(default_factory=list)
    adjudicator: str | None = None
    entity_kappa: float | None = Field(default=None, ge=-1.0, le=1.0)
    bbox_iou_mean: float | None = Field(default=None, ge=0.0, le=1.0)
    disagreements: list[str] = Field(default_factory=list)


class GoldDocument(BaseModel):
    model_config = CONFIG

    schema_version: Literal["h4a.gold/1.0"] = "h4a.gold/1.0"
    item_id: str = Field(min_length=1)
    text_blocks: list[TextBlock] = Field(default_factory=list)
    table_cells: list[TableCell] = Field(default_factory=list)
    formulas: list[Formula] = Field(default_factory=list)
    code_lines: list[CodeLine] = Field(default_factory=list)
    visual_boxes: list[VisualBox] = Field(default_factory=list)
    reading_order: list[str] = Field(default_factory=list)
    task_truth: list[TaskTruth] = Field(default_factory=list)
    annotation: Annotation = Field(default_factory=Annotation)


def load_gold(path: Path | str) -> GoldDocument:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return GoldDocument.model_validate(payload)


def normalize_unit(unit: str) -> str:
    """Normalize common unit spellings before exact comparison."""
    value = unit.strip().lower().replace("μ", "u").replace("µ", "u")
    value = value.replace("％", "%").replace("‰", "permille")
    value = value.rstrip(".")
    return _WHITESPACE.sub("", value)


def normalize_numeric_literal(value: str) -> str:
    """Normalize a printed number without changing its value."""
    text = value.strip().replace("−", "-").replace("–", "-")
    text = text.replace("，", ",").replace(" ", "").replace("\u00a0", "")
    return text


def numeric_signature(
    value: str, *, unit: str | None = None, sign: str | None = None
) -> tuple[str, str, str]:
    """Return the exact ``(numeric, unit, sign)`` comparison triple."""
    return (
        normalize_numeric_literal(value),
        normalize_unit(unit) if unit else "",
        (sign or "").strip().lower(),
    )


def _check_sensitive(block: TextBlock) -> list[Violation]:
    violations: list[Violation] = []
    for span in block.sensitive:
        if span.end < span.start or span.end > len(block.text):
            violations.append(
                Violation(
                    code="gold.sensitive_span",
                    message="sensitive span is outside the block text",
                    item_id=block.block_id,
                )
            )
            continue
        if block.text[span.start : span.end] != span.text:
            violations.append(
                Violation(
                    code="gold.sensitive_text",
                    message="sensitive span text does not match its offsets",
                    item_id=block.block_id,
                )
            )
    return violations


def validate_gold(
    gold: GoldDocument, *, strict: bool = True
) -> list[Violation]:
    """Validate a gold document; strict mode enforces agreement thresholds."""
    violations: list[Violation] = []
    block_ids = [block.block_id for block in gold.text_blocks]
    duplicates = {value for value in block_ids if block_ids.count(value) > 1}
    for duplicate in sorted(duplicates):
        violations.append(
            Violation(
                code="gold.duplicate_block_id",
                message="text block ids must be unique",
                item_id=duplicate,
            )
        )
    for block in gold.text_blocks:
        violations.extend(_check_sensitive(block))

    seen_cells: set[tuple[int, int]] = set()
    for cell in gold.table_cells:
        key = (cell.row, cell.col)
        if key in seen_cells:
            violations.append(
                Violation(
                    code="gold.duplicate_table_cell",
                    message="table cell coordinates must be unique",
                    item_id=gold.item_id,
                    details={"row": cell.row, "col": cell.col},
                )
            )
        seen_cells.add(key)

    formula_ids = [formula.formula_id for formula in gold.formulas]
    if len(set(formula_ids)) != len(formula_ids):
        violations.append(
            Violation(
                code="gold.duplicate_formula_id",
                message="formula ids must be unique",
                item_id=gold.item_id,
            )
        )
    task_ids = [task.task_id for task in gold.task_truth]
    if len(set(task_ids)) != len(task_ids):
        violations.append(
            Violation(
                code="gold.duplicate_task_id",
                message="task ids must be unique",
                item_id=gold.item_id,
            )
        )
    known_blocks = set(block_ids)
    for reference in gold.reading_order:
        if reference not in known_blocks:
            violations.append(
                Violation(
                    code="gold.reading_order_reference",
                    message="reading_order references an unknown text block",
                    item_id=gold.item_id,
                    details={"reference": reference},
                )
            )
    if strict:
        annotation = gold.annotation
        if annotation.entity_kappa is not None and annotation.entity_kappa < 0.85:
            violations.append(
                Violation(
                    code="gold.entity_kappa",
                    message="entity kappa must be at least 0.85",
                    item_id=gold.item_id,
                )
            )
        if (
            annotation.bbox_iou_mean is not None
            and annotation.bbox_iou_mean < 0.80
        ):
            violations.append(
                Violation(
                    code="gold.bbox_iou",
                    message="mean bbox IoU must be at least 0.80",
                    item_id=gold.item_id,
                )
            )
    return violations


def validate_labels(
    item_id: str,
    split: SplitName,
    labels: Labels | None,
    *,
    synthetic: bool,
    strict: bool = True,
) -> list[Violation]:
    """Validate manifest label references for one benchmark item."""
    if not strict:
        return []
    if split is SplitName.DEV_SYNTH and synthetic:
        return []
    if labels is None:
        return [
            Violation(
                code="labels.required",
                message="non-synthetic benchmark items require gold labels",
                item_id=item_id,
            )
        ]
    violations: list[Violation] = []
    if labels.gold_path:
        if not is_safe_relative_path(labels.gold_path):
            violations.append(
                Violation(
                    code="labels.unsafe_gold_path",
                    message="gold_path must be relative and traversal-free",
                    item_id=item_id,
                    path=labels.gold_path,
                )
            )
        if labels.gold_sha256 is None:
            violations.append(
                Violation(
                    code="labels.gold_sha",
                    message="gold_path requires gold_sha256",
                    item_id=item_id,
                )
            )
    if split is SplitName.HOLDOUT_EVAL:
        if len(set(labels.annotators)) < 2:
            violations.append(
                Violation(
                    code="labels.holdout_annotators",
                    message="holdout items require two independent annotators",
                    item_id=item_id,
                )
            )
        if not labels.adjudicator:
            violations.append(
                Violation(
                    code="labels.holdout_adjudicator",
                    message="holdout items require an adjudicator",
                    item_id=item_id,
                )
            )
        if labels.gold_path is None:
            violations.append(
                Violation(
                    code="labels.holdout_gold",
                    message="holdout items require a frozen gold file",
                    item_id=item_id,
                )
            )
    if labels.annotators and len(set(labels.annotators)) != len(labels.annotators):
        violations.append(
            Violation(
                code="labels.duplicate_annotators",
                message="annotator ids must be unique",
                item_id=item_id,
            )
        )
    agreement = labels.agreement
    if agreement is not None:
        if agreement.kappa < 0.85:
            violations.append(
                Violation(
                    code="labels.kappa",
                    message="annotation kappa must be at least 0.85",
                    item_id=item_id,
                    details={"kappa": agreement.kappa},
                )
            )
        if agreement.bbox_iou_mean is not None and agreement.bbox_iou_mean < 0.80:
            violations.append(
                Violation(
                    code="labels.bbox_iou",
                    message="mean bbox IoU must be at least 0.80",
                    item_id=item_id,
                    details={"bbox_iou_mean": agreement.bbox_iou_mean},
                )
            )
    return violations


def unconfirmable_ratio(gold: GoldDocument) -> float:
    """Share of annotation units explicitly marked unconfirmable."""
    units = (
        len(gold.text_blocks)
        + len(gold.table_cells)
        + len(gold.formulas)
        + len(gold.code_lines)
    )
    if units == 0:
        return 0.0
    unconfirmable_blocks = sum(
        1 for block in gold.text_blocks if block.unconfirmable
    )
    unconfirmable_facts = sum(
        len(task.unconfirmable) for task in gold.task_truth
    )
    return min(1.0, (unconfirmable_blocks + unconfirmable_facts) / units)


def iter_sensitive_text(blocks: Iterable[TextBlock]) -> list[str]:
    """Return every sensitive span text, useful for redaction scoring."""
    return [span.text for block in blocks for span in block.sensitive]


def gold_to_dict(gold: GoldDocument) -> dict[str, Any]:
    return gold.model_dump(mode="json", by_alias=True)
