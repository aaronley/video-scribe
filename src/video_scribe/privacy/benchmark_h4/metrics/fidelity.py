"""Fidelity metrics and the restoration admission gate."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..constants import FLOAT_EPSILON
from ..taxonomy import PolicyOutcome

_WHITESPACE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    return _WHITESPACE.sub(" ", text.strip())


def levenshtein(reference: str, hypothesis: str) -> int:
    """Levenshtein edit distance with O(min(n, m)) memory."""
    if len(reference) < len(hypothesis):
        reference, hypothesis = hypothesis, reference
    if not hypothesis:
        return len(reference)
    previous = list(range(len(hypothesis) + 1))
    for row_index, ref_char in enumerate(reference, start=1):
        current = [row_index]
        for column_index, hyp_char in enumerate(hypothesis, start=1):
            cost = 0 if ref_char == hyp_char else 1
            current.append(
                min(
                    current[column_index - 1] + 1,
                    previous[column_index] + 1,
                    previous[column_index - 1] + cost,
                )
            )
        previous = current
    return previous[-1]


def compute_cer(reference: str, hypothesis: str) -> float:
    """Character error rate against the (possibly empty) reference."""
    if not reference:
        return 0.0 if not hypothesis else 1.0
    return levenshtein(reference, hypothesis) / len(reference)


def _levenshtein_tokens(left: Sequence[str], right: Sequence[str]) -> int:
    """Levenshtein distance over token sequences."""
    if len(left) < len(right):
        left, right = right, left
    if not right:
        return len(left)
    previous = list(range(len(right) + 1))
    for left_index, left_token in enumerate(left, start=1):
        current = [left_index]
        for right_index, right_token in enumerate(right, start=1):
            cost = 0 if left_token == right_token else 1
            current.append(
                min(
                    current[right_index - 1] + 1,
                    previous[right_index] + 1,
                    previous[right_index - 1] + cost,
                )
            )
        previous = current
    return previous[-1]


def compute_wer(reference: str, hypothesis: str) -> float:
    """Word error rate measured over whitespace tokens."""
    reference_words = normalize_text(reference).split()
    hypothesis_words = normalize_text(hypothesis).split()
    if not reference_words:
        return 0.0 if not hypothesis_words else 1.0
    return _levenshtein_tokens(reference_words, hypothesis_words) / len(
        reference_words
    )


def _flatten_pixels(values: Sequence[Any]) -> list[float]:
    flattened: list[float] = []
    for value in values:
        if isinstance(value, (str, bytes)):
            raise TypeError("pixel data must be numeric")
        try:
            nested = iter(value)
        except TypeError:
            flattened.append(float(value))
        else:
            flattened.extend(_flatten_pixels(list(nested)))
    return flattened


def compute_psnr(
    reference: Sequence[Any],
    test: Sequence[Any],
    *,
    data_range: float = 255.0,
) -> float:
    """Peak signal-to-noise ratio; identical inputs return ``inf``."""
    reference_pixels = _flatten_pixels(reference)
    test_pixels = _flatten_pixels(test)
    if len(reference_pixels) != len(test_pixels):
        raise ValueError("PSNR requires equal-length samples")
    if not reference_pixels:
        raise ValueError("PSNR requires at least one sample")
    if data_range <= 0:
        raise ValueError("data_range must be positive")
    mse = sum(
        (left - right) ** 2
        for left, right in zip(reference_pixels, test_pixels, strict=False)
    ) / len(reference_pixels)
    if mse == 0.0:
        return math.inf
    return 10.0 * math.log10(data_range * data_range / mse)


def compute_ssim_approx(
    reference: Sequence[Any],
    test: Sequence[Any],
    *,
    data_range: float = 255.0,
) -> float:
    """Global SSIM approximation using the standard stabilization constants."""
    reference_pixels = _flatten_pixels(reference)
    test_pixels = _flatten_pixels(test)
    if len(reference_pixels) != len(test_pixels):
        raise ValueError("SSIM requires equal-length samples")
    if not reference_pixels:
        raise ValueError("SSIM requires at least one sample")
    if data_range <= 0:
        raise ValueError("data_range must be positive")
    count = len(reference_pixels)
    mean_ref = sum(reference_pixels) / count
    mean_test = sum(test_pixels) / count
    var_ref = sum((value - mean_ref) ** 2 for value in reference_pixels) / count
    var_test = sum((value - mean_test) ** 2 for value in test_pixels) / count
    covariance = (
        sum(
            (left - mean_ref) * (right - mean_test)
            for left, right in zip(reference_pixels, test_pixels, strict=False)
        )
        / count
    )
    c1 = (0.01 * data_range) ** 2
    c2 = (0.03 * data_range) ** 2
    numerator = (2.0 * mean_ref * mean_test + c1) * (2.0 * covariance + c2)
    denominator = (mean_ref**2 + mean_test**2 + c1) * (var_ref + var_test + c2)
    if denominator == 0.0:
        return 1.0
    return max(-1.0, min(1.0, numerator / denominator))


def _set_f1(expected: Iterable[Any], actual: Iterable[Any]) -> float:
    expected_set = set(expected)
    actual_set = set(actual)
    if not expected_set and not actual_set:
        return 1.0
    if not expected_set or not actual_set:
        return 0.0
    overlap = len(expected_set & actual_set)
    if overlap == 0:
        return 0.0
    precision = overlap / len(actual_set)
    recall = overlap / len(expected_set)
    return 2.0 * precision * recall / (precision + recall)


CellInput = Mapping[tuple[int, int], str] | Iterable[tuple[int, int, str]]


def _cell_set(cells: CellInput) -> set[tuple[int, int, str]]:
    if isinstance(cells, Mapping):
        return {
            (row, column, normalize_text(text))
            for (row, column), text in cells.items()
        }
    return {
        (row, column, normalize_text(text)) for row, column, text in cells
    }


def compute_table_cell_f1(expected: CellInput, actual: CellInput) -> float:
    """Cell-level F1 on ``(row, column, normalized text)`` triples."""
    return _set_f1(_cell_set(expected), _cell_set(actual))


def compute_formula_exact_match(
    expected: Iterable[str], actual: Iterable[str]
) -> float:
    """Exact-match F1 over normalized formula strings."""
    return _set_f1(
        (normalize_text(value) for value in expected),
        (normalize_text(value) for value in actual),
    )


def compute_code_exact_match(expected: Iterable[str], actual: Iterable[str]) -> float:
    """Exact-match F1 over normalized code lines."""
    return _set_f1(
        (normalize_text(value) for value in expected),
        (normalize_text(value) for value in actual),
    )


def compute_heading_hierarchy_f1(
    expected: Iterable[tuple[int, str]],
    actual: Iterable[tuple[int, str]],
) -> float:
    """F1 over ``(level, normalized heading)`` pairs."""
    expected_set = {(level, normalize_text(text)) for level, text in expected}
    actual_set = {(level, normalize_text(text)) for level, text in actual}
    return _set_f1(expected_set, actual_set)


def compute_reading_order_kendall(
    reference: Sequence[str], hypothesis: Sequence[str]
) -> float:
    """Normalized Kendall tau distance; identical orders score ``0.0``."""
    if set(reference) != set(hypothesis) or len(reference) != len(hypothesis):
        return 1.0 if reference or hypothesis else 0.0
    if len(reference) < 2:
        return 0.0
    reference_position = {item: index for index, item in enumerate(reference)}
    hypothesis_position = {
        item: index for index, item in enumerate(hypothesis)
    }
    discordant = 0
    comparable = 0
    for left_index in range(len(reference)):
        for right_index in range(left_index + 1, len(reference)):
            left = reference[left_index]
            right = reference[right_index]
            comparable += 1
            reference_order = reference_position[left] < reference_position[right]
            hypothesis_order = hypothesis_position[left] < hypothesis_position[right]
            if reference_order != hypothesis_order:
                discordant += 1
    if comparable == 0:
        return 0.0
    return discordant / comparable


@dataclass(frozen=True)
class FidelityMetrics:
    body_retention: float | None = None
    over_redaction_rate: float | None = None
    cer: float | None = None
    wer: float | None = None
    reading_order_kendall: float | None = None
    table_cell_f1: float | None = None
    formula_exact_match: float | None = None
    code_exact_match: float | None = None
    heading_hierarchy_f1: float | None = None
    numeric_unit_sign_accuracy: float | None = None
    redaction_precision: float | None = None
    redaction_recall: float | None = None
    provenance_retention: float | None = None
    unconfirmable_ratio: float | None = None

    def to_dict(self) -> dict[str, float | None]:
        return {
            "body_retention": self.body_retention,
            "over_redaction_rate": self.over_redaction_rate,
            "cer": self.cer,
            "wer": self.wer,
            "reading_order_kendall": self.reading_order_kendall,
            "table_cell_f1": self.table_cell_f1,
            "formula_exact_match": self.formula_exact_match,
            "code_exact_match": self.code_exact_match,
            "heading_hierarchy_f1": self.heading_hierarchy_f1,
            "numeric_unit_sign_accuracy": self.numeric_unit_sign_accuracy,
            "redaction_precision": self.redaction_precision,
            "redaction_recall": self.redaction_recall,
            "provenance_retention": self.provenance_retention,
            "unconfirmable_ratio": self.unconfirmable_ratio,
        }


@dataclass(frozen=True)
class FidelityThresholds:
    body_retention_min: float = 0.99
    over_redaction_max: float = 0.01
    cer_max_clean: float = 0.02
    cer_max_mobile: float = 0.05
    wer_max_clean: float = 0.04
    wer_max_mobile: float = 0.08
    reading_order_kendall_max: float = 0.05
    table_cell_f1_min: float = 0.95
    formula_exact_match_min: float = 0.95
    code_exact_match_min: float = 0.99
    heading_hierarchy_f1_min: float = 0.95
    numeric_unit_sign_accuracy_min: float = 1.0
    redaction_precision_min: float = 0.90
    redaction_recall_min: float = 0.95
    provenance_retention_min: float = 1.0

    def to_dict(self) -> dict[str, float]:
        return {
            "body_retention_min": self.body_retention_min,
            "over_redaction_max": self.over_redaction_max,
            "cer_max_clean": self.cer_max_clean,
            "cer_max_mobile": self.cer_max_mobile,
            "wer_max_clean": self.wer_max_clean,
            "wer_max_mobile": self.wer_max_mobile,
            "reading_order_kendall_max": self.reading_order_kendall_max,
            "table_cell_f1_min": self.table_cell_f1_min,
            "formula_exact_match_min": self.formula_exact_match_min,
            "code_exact_match_min": self.code_exact_match_min,
            "heading_hierarchy_f1_min": self.heading_hierarchy_f1_min,
            "numeric_unit_sign_accuracy_min": self.numeric_unit_sign_accuracy_min,
            "redaction_precision_min": self.redaction_precision_min,
            "redaction_recall_min": self.redaction_recall_min,
            "provenance_retention_min": self.provenance_retention_min,
        }


@dataclass(frozen=True)
class FidelityGateResult:
    status: str
    breaches: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    rollback_required: bool = False
    recommended_outcome: PolicyOutcome | None = None
    metrics: FidelityMetrics = field(default_factory=FidelityMetrics)
    thresholds: FidelityThresholds = field(default_factory=FidelityThresholds)

    @property
    def passed(self) -> bool:
        return self.status == "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "passed": self.passed,
            "breaches": list(self.breaches),
            "missing": list(self.missing),
            "rollback_required": self.rollback_required,
            "recommended_outcome": (
                str(self.recommended_outcome)
                if self.recommended_outcome is not None
                else None
            ),
            "metrics": self.metrics.to_dict(),
            "thresholds": self.thresholds.to_dict(),
        }


@dataclass(frozen=True)
class FidelityGateEvaluator:
    """Apply the frozen fidelity thresholds and roll back on breach."""

    thresholds: FidelityThresholds = field(default_factory=FidelityThresholds)

    def evaluate(
        self, metrics: FidelityMetrics, *, mobile: bool = False
    ) -> FidelityGateResult:
        t = self.thresholds
        breaches: list[str] = []
        missing: list[str] = []
        checks: tuple[tuple[str, float | None, str, float], ...] = (
            ("body_retention", metrics.body_retention, ">=", t.body_retention_min),
            (
                "over_redaction_rate",
                metrics.over_redaction_rate,
                "<=",
                t.over_redaction_max,
            ),
            (
                "cer",
                metrics.cer,
                "<=",
                t.cer_max_mobile if mobile else t.cer_max_clean,
            ),
            (
                "wer",
                metrics.wer,
                "<=",
                t.wer_max_mobile if mobile else t.wer_max_clean,
            ),
            (
                "reading_order_kendall",
                metrics.reading_order_kendall,
                "<=",
                t.reading_order_kendall_max,
            ),
            (
                "table_cell_f1",
                metrics.table_cell_f1,
                ">=",
                t.table_cell_f1_min,
            ),
            (
                "formula_exact_match",
                metrics.formula_exact_match,
                ">=",
                t.formula_exact_match_min,
            ),
            (
                "code_exact_match",
                metrics.code_exact_match,
                ">=",
                t.code_exact_match_min,
            ),
            (
                "heading_hierarchy_f1",
                metrics.heading_hierarchy_f1,
                ">=",
                t.heading_hierarchy_f1_min,
            ),
            (
                "numeric_unit_sign_accuracy",
                metrics.numeric_unit_sign_accuracy,
                ">=",
                t.numeric_unit_sign_accuracy_min,
            ),
            (
                "redaction_precision",
                metrics.redaction_precision,
                ">=",
                t.redaction_precision_min,
            ),
            (
                "redaction_recall",
                metrics.redaction_recall,
                ">=",
                t.redaction_recall_min,
            ),
            (
                "provenance_retention",
                metrics.provenance_retention,
                ">=",
                t.provenance_retention_min,
            ),
        )
        for name, value, operator, limit in checks:
            if value is None:
                missing.append(name)
                continue
            if operator == ">=":
                failed = value + FLOAT_EPSILON < limit
            else:
                failed = value > limit + FLOAT_EPSILON
            if failed:
                breaches.append(f"{name}={value:.6f} {operator} {limit:.6f}")
        if breaches:
            return FidelityGateResult(
                status="FAIL",
                breaches=tuple(breaches),
                missing=tuple(missing),
                rollback_required=True,
                recommended_outcome=PolicyOutcome.LOCAL_ONLY,
                metrics=metrics,
                thresholds=t,
            )
        if missing:
            return FidelityGateResult(
                status="UNVERIFIED",
                missing=tuple(missing),
                rollback_required=False,
                recommended_outcome=PolicyOutcome.REVIEW,
                metrics=metrics,
                thresholds=t,
            )
        return FidelityGateResult(
            status="PASS",
            metrics=metrics,
            thresholds=t,
        )
