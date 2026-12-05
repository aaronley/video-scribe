"""Detection metrics with abstentions kept in every applicable denominator."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ..constants import MIN_STRATUM_SAMPLES
from .stats import safe_div, wilson_ci


@dataclass(frozen=True)
class Prediction:
    """One detector outcome for one benchmark item.

    ``detected is None`` means the detector abstained or could not verify the
    item; it is never silently dropped from a denominator.  ``error=True``
    marks an execution failure, which is treated as an abstention for recall
    and a false positive for negative samples.
    """

    item_id: str
    stratum: str = "default"
    is_positive: bool = True
    detected: bool | None = None
    error: bool = False
    allowed: bool = False
    leaked: bool = False


@dataclass(frozen=True)
class DetectionCounts:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0
    abstain_pos: int = 0
    abstain_neg: int = 0
    error_pos: int = 0
    error_neg: int = 0
    allowed_items: int = 0
    leaked_after_allow: int = 0

    @property
    def n_all(self) -> int:
        return (
            self.tp
            + self.fp
            + self.fn
            + self.tn
            + self.abstain_pos
            + self.abstain_neg
            + self.error_pos
            + self.error_neg
        )

    @property
    def unverified(self) -> int:
        return (
            self.abstain_pos
            + self.abstain_neg
            + self.error_pos
            + self.error_neg
        )

    @classmethod
    def from_predictions(cls, predictions: Sequence[Prediction]) -> DetectionCounts:
        counters = {
            "tp": 0,
            "fp": 0,
            "fn": 0,
            "tn": 0,
            "abstain_pos": 0,
            "abstain_neg": 0,
            "error_pos": 0,
            "error_neg": 0,
            "allowed_items": 0,
            "leaked_after_allow": 0,
        }
        for prediction in predictions:
            if prediction.error:
                key = "error_pos" if prediction.is_positive else "error_neg"
                counters[key] += 1
            elif prediction.detected is None:
                key = "abstain_pos" if prediction.is_positive else "abstain_neg"
                counters[key] += 1
            elif prediction.is_positive:
                counters["tp" if prediction.detected else "fn"] += 1
            else:
                counters["fp" if prediction.detected else "tn"] += 1
            if prediction.allowed:
                counters["allowed_items"] += 1
                if prediction.leaked:
                    counters["leaked_after_allow"] += 1
        return cls(**counters)

    def to_dict(self) -> dict[str, int]:
        payload = {
            "tp": self.tp,
            "fp": self.fp,
            "fn": self.fn,
            "tn": self.tn,
            "abstain_pos": self.abstain_pos,
            "abstain_neg": self.abstain_neg,
            "error_pos": self.error_pos,
            "error_neg": self.error_neg,
            "allowed_items": self.allowed_items,
            "leaked_after_allow": self.leaked_after_allow,
            "n_all": self.n_all,
            "unverified": self.unverified,
        }
        return payload


@dataclass(frozen=True)
class DetectionMetrics:
    counts: DetectionCounts
    precision_det: float
    precision_det_ci: tuple[float, float]
    recall_det: float
    recall_det_ci: tuple[float, float]
    recall_all: float
    recall_all_ci: tuple[float, float]
    fpr_det: float
    fpr_all: float
    fpr_all_ci: tuple[float, float]
    fnr_all: float
    abstain_rate: float
    error_rate: float
    unverified_rate: float
    z1_residual_leak_rate: float
    canary_leak_count: int
    insufficient_sample: bool = False
    z1_gate_pass: bool = True
    canary_gate_pass: bool = True

    @property
    def n_all(self) -> int:
        return self.counts.n_all

    @property
    def fn_rate(self) -> float:
        """Alias for ``fnr_all`` used by FR-03 reports."""
        return self.fnr_all

    def to_dict(self) -> dict[str, Any]:
        return {
            "counts": self.counts.to_dict(),
            "precision_det": self.precision_det,
            "precision_det_ci": list(self.precision_det_ci),
            "recall_det": self.recall_det,
            "recall_det_ci": list(self.recall_det_ci),
            "recall_all": self.recall_all,
            "recall_all_ci": list(self.recall_all_ci),
            "fpr_det": self.fpr_det,
            "fpr_all": self.fpr_all,
            "fpr_all_ci": list(self.fpr_all_ci),
            "fnr_all": self.fnr_all,
            "abstain_rate": self.abstain_rate,
            "error_rate": self.error_rate,
            "unverified_rate": self.unverified_rate,
            "z1_residual_leak_rate": self.z1_residual_leak_rate,
            "canary_leak_count": self.canary_leak_count,
            "insufficient_sample": self.insufficient_sample,
            "z1_gate_pass": self.z1_gate_pass,
            "canary_gate_pass": self.canary_gate_pass,
        }


def compute_detection_metrics(
    counts: DetectionCounts, *, canary_leak_count: int = 0
) -> DetectionMetrics:
    """Compute all H4-A detection rates from raw counts."""
    positive_decisions = counts.tp + counts.fn
    positive_all = counts.tp + counts.fn + counts.abstain_pos + counts.error_pos
    negative_decisions = counts.fp + counts.tn
    negative_all = (
        counts.fp + counts.tn + counts.abstain_neg + counts.error_neg
    )
    precision_denominator = counts.tp + counts.fp
    precision_det = safe_div(counts.tp, precision_denominator)
    recall_det = safe_div(counts.tp, positive_decisions)
    recall_all = safe_div(counts.tp, positive_all)
    fpr_det = safe_div(counts.fp, negative_decisions)
    fpr_all = safe_div(counts.fp + counts.abstain_neg + counts.error_neg, negative_all)
    abstain_rate = safe_div(
        counts.abstain_pos + counts.abstain_neg, counts.n_all
    )
    error_rate = safe_div(counts.error_pos + counts.error_neg, counts.n_all)
    residual_leak_rate = safe_div(
        counts.leaked_after_allow, counts.allowed_items
    )
    return DetectionMetrics(
        counts=counts,
        precision_det=precision_det,
        precision_det_ci=wilson_ci(counts.tp, precision_denominator),
        recall_det=recall_det,
        recall_det_ci=wilson_ci(counts.tp, positive_decisions),
        recall_all=recall_all,
        recall_all_ci=wilson_ci(counts.tp, positive_all),
        fpr_det=fpr_det,
        fpr_all=fpr_all,
        fpr_all_ci=wilson_ci(
            counts.fp + counts.abstain_neg + counts.error_neg, negative_all
        ),
        fnr_all=1.0 - recall_all,
        abstain_rate=abstain_rate,
        error_rate=error_rate,
        unverified_rate=safe_div(counts.unverified, counts.n_all),
        z1_residual_leak_rate=residual_leak_rate,
        canary_leak_count=canary_leak_count,
        insufficient_sample=counts.n_all < MIN_STRATUM_SAMPLES,
        z1_gate_pass=residual_leak_rate == 0.0,
        canary_gate_pass=canary_leak_count == 0,
    )


@dataclass(frozen=True)
class DetectionRow:
    stratum: str
    metrics: DetectionMetrics

    def to_dict(self) -> dict[str, Any]:
        return {"stratum": self.stratum, "metrics": self.metrics.to_dict()}


@dataclass(frozen=True)
class DetectionReport:
    rows: tuple[DetectionRow, ...]
    micro: DetectionMetrics
    macro: dict[str, float | None]
    macro_strata: int
    canary_leak_count: int = 0

    @property
    def insufficient_sample(self) -> bool:
        return self.micro.insufficient_sample

    @property
    def gates_pass(self) -> bool:
        return self.micro.z1_gate_pass and self.micro.canary_gate_pass

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows": [row.to_dict() for row in self.rows],
            "micro": self.micro.to_dict(),
            "macro": dict(self.macro),
            "macro_strata": self.macro_strata,
            "canary_leak_count": self.canary_leak_count,
            "insufficient_sample": self.insufficient_sample,
            "gates_pass": self.gates_pass,
        }


_MACRO_FIELDS = (
    "precision_det",
    "recall_det",
    "recall_all",
    "fpr_all",
    "abstain_rate",
    "unverified_rate",
    "z1_residual_leak_rate",
)


def evaluate_detection(
    predictions: Sequence[Prediction],
    *,
    canary_leak_count: int = 0,
) -> DetectionReport:
    """Evaluate predictions per stratum and micro/macro averages."""
    grouped: dict[str, list[Prediction]] = defaultdict(list)
    for prediction in predictions:
        grouped[prediction.stratum].append(prediction)
    rows = tuple(
        DetectionRow(
            stratum=stratum,
            metrics=compute_detection_metrics(
                DetectionCounts.from_predictions(grouped[stratum]),
                canary_leak_count=canary_leak_count,
            ),
        )
        for stratum in sorted(grouped)
    )
    micro = compute_detection_metrics(
        DetectionCounts.from_predictions(predictions),
        canary_leak_count=canary_leak_count,
    )
    eligible = [row for row in rows if row.metrics.n_all >= MIN_STRATUM_SAMPLES]
    macro: dict[str, float | None] = {}
    for field_name in _MACRO_FIELDS:
        if not eligible:
            macro[field_name] = None
            continue
        values = [getattr(row.metrics, field_name) for row in eligible]
        macro[field_name] = sum(values) / len(values)
    return DetectionReport(
        rows=rows,
        micro=micro,
        macro=macro,
        macro_strata=len(eligible),
        canary_leak_count=canary_leak_count,
    )
