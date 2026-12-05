"""Small, deterministic statistical helpers used by every H4-A metric."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

from ..constants import Z_95


def safe_div(numerator: float, denominator: float, *, default: float = 0.0) -> float:
    """Divide without raising on a zero denominator."""
    if denominator == 0:
        return default
    return numerator / denominator


def mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def wilson_ci(
    successes: int,
    total: int,
    *,
    z: float = Z_95,
) -> tuple[float, float]:
    """Return the Wilson score interval for a binomial proportion."""
    if total <= 0:
        return (0.0, 1.0)
    if successes < 0 or successes > total:
        raise ValueError("successes must be between 0 and total")
    p = successes / total
    denominator = 1.0 + z * z / total
    center = (p + z * z / (2.0 * total)) / denominator
    half_width = (
        z
        * math.sqrt(p * (1.0 - p) / total + z * z / (4.0 * total * total))
        / denominator
    )
    lower = max(0.0, center - half_width)
    upper = min(1.0, center + half_width)
    return (lower, upper)


def rule_of_three(total: int) -> float:
    """Upper bound for zero observed events (the rule of three)."""
    if total <= 0:
        return 1.0
    return 3.0 / total


def nearest_rank_percentile(values: Sequence[float], percentile: float) -> float:
    """Nearest-rank percentile: ``sorted[ceil(p/100 * n) - 1]``."""
    if not values:
        raise ValueError("percentile requires at least one value")
    if not 0.0 < percentile <= 100.0:
        raise ValueError("percentile must be in (0, 100]")
    ordered = sorted(values)
    rank = math.ceil(percentile / 100.0 * len(ordered))
    index = min(max(rank - 1, 0), len(ordered) - 1)
    return ordered[index]


@dataclass(frozen=True)
class PercentileSummary:
    count: int
    minimum: float
    maximum: float
    mean: float
    p50: float
    p95: float
    p99: float

    def to_dict(self) -> dict[str, float | int]:
        return {
            "count": self.count,
            "min": self.minimum,
            "max": self.maximum,
            "mean": self.mean,
            "p50": self.p50,
            "p95": self.p95,
            "p99": self.p99,
        }


def percentile_summary(values: Sequence[float]) -> PercentileSummary:
    if not values:
        raise ValueError("percentile summary requires at least one value")
    return PercentileSummary(
        count=len(values),
        minimum=min(values),
        maximum=max(values),
        mean=mean(values),
        p50=nearest_rank_percentile(values, 50.0),
        p95=nearest_rank_percentile(values, 95.0),
        p99=nearest_rank_percentile(values, 99.0),
    )


@dataclass(frozen=True)
class BootstrapResult:
    observed_delta: float
    lower: float
    upper: float
    resamples: int
    confidence: float

    def to_dict(self) -> dict[str, float | int]:
        return {
            "observed_delta": self.observed_delta,
            "lower": self.lower,
            "upper": self.upper,
            "resamples": self.resamples,
            "confidence": self.confidence,
        }


def paired_bootstrap_ci(
    baseline: Sequence[float],
    candidate: Sequence[float],
    *,
    resamples: int = 2000,
    seed: int = 1337,
    confidence: float = 0.95,
) -> BootstrapResult:
    """Paired bootstrap confidence interval for ``candidate - baseline``."""
    if len(baseline) != len(candidate):
        raise ValueError("paired bootstrap requires equal-length samples")
    if not baseline:
        raise ValueError("paired bootstrap requires at least one pair")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be in (0, 1)")
    differences = [
        float(right) - float(left)
        for left, right in zip(baseline, candidate, strict=False)
    ]
    observed = mean(differences)
    rng = random.Random(seed)
    sample_count = len(differences)
    bootstrapped: list[float] = []
    for _ in range(resamples):
        total = 0.0
        for _ in range(sample_count):
            total += differences[rng.randrange(sample_count)]
        bootstrapped.append(total / sample_count)
    alpha = (1.0 - confidence) / 2.0
    lower = nearest_rank_percentile(bootstrapped, alpha * 100.0)
    upper = nearest_rank_percentile(bootstrapped, (1.0 - alpha) * 100.0)
    return BootstrapResult(
        observed_delta=observed,
        lower=lower,
        upper=upper,
        resamples=resamples,
        confidence=confidence,
    )


def cohen_kappa(left: Sequence[str], right: Sequence[str]) -> float:
    """Cohen's kappa for two equally sized label sequences."""
    if len(left) != len(right):
        raise ValueError("kappa requires equal-length label sequences")
    if not left:
        raise ValueError("kappa requires at least one label")
    labels = sorted(set(left) | set(right))
    total = len(left)
    observed = sum(
        1 for a, b in zip(left, right, strict=False) if a == b
    ) / total
    expected = 0.0
    for label in labels:
        expected += (left.count(label) / total) * (right.count(label) / total)
    if expected == 1.0:
        return 1.0
    return (observed - expected) / (1.0 - expected)


def iou(box_a: Sequence[float], box_b: Sequence[float]) -> float:
    """Intersection over union for two ``[x0, y0, x1, y1]`` boxes."""
    if len(box_a) != 4 or len(box_b) != 4:
        raise ValueError("IoU requires four coordinates per box")
    ax0, ay0, ax1, ay1 = (float(value) for value in box_a)
    bx0, by0, bx1, by1 = (float(value) for value in box_b)
    if ax1 < ax0 or ay1 < ay0 or bx1 < bx0 or by1 < by0:
        raise ValueError("box coordinates must be ordered x0 <= x1 and y0 <= y1")
    inter_width = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    inter_height = max(0.0, min(ay1, by1) - max(ay0, by0))
    intersection = inter_width * inter_height
    union = (ax1 - ax0) * (ay1 - ay0) + (bx1 - bx0) * (by1 - by0) - intersection
    return safe_div(intersection, union)


def linear_regression_slope(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Least-squares slope of ``ys`` against ``xs``."""
    if len(xs) != len(ys):
        raise ValueError("slope requires equal-length sequences")
    if len(xs) < 2:
        return 0.0
    x_mean = mean(xs)
    y_mean = mean(ys)
    covariance = sum(
        (x - x_mean) * (y - y_mean) for x, y in zip(xs, ys, strict=False)
    )
    variance = sum((x - x_mean) ** 2 for x in xs)
    return safe_div(covariance, variance)
