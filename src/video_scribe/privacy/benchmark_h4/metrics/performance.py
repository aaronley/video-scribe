"""Latency, memory and long-run flatness reporting for H4-A."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..constants import (
    SCAN_FLATNESS_MAX_SLOPE_MB_PER_MIN,
    SCAN_FLATNESS_MAX_SPAN_MB,
    SCAN_LONG_RUN_MAX_RSS_MB,
    TIER1_BUDGETS,
    TIER2_BUDGETS,
    TIMING_BUDGETS,
)
from .stats import (
    linear_regression_slope,
    mean,
    nearest_rank_percentile,
    safe_div,
)


@dataclass(frozen=True)
class LatencyMemorySummary:
    scenario: str
    count: int
    total_seconds: float
    throughput_per_sec: float
    mean_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    peak_rss_mb: float
    peak_vram_mb: float = 0.0

    @classmethod
    def from_samples(
        cls,
        durations_s: Sequence[float],
        *,
        scenario: str = "default",
        peak_rss_mb: float = 0.0,
        peak_vram_mb: float = 0.0,
        total_seconds: float | None = None,
    ) -> LatencyMemorySummary:
        if not durations_s:
            raise ValueError("latency summary requires at least one sample")
        if any(value < 0 for value in durations_s):
            raise ValueError("durations must be non-negative")
        elapsed = total_seconds if total_seconds is not None else sum(durations_s)
        if elapsed < 0:
            raise ValueError("total_seconds must be non-negative")
        milliseconds = [value * 1000.0 for value in durations_s]
        return cls(
            scenario=scenario,
            count=len(durations_s),
            total_seconds=elapsed,
            throughput_per_sec=safe_div(len(durations_s), elapsed),
            mean_ms=mean(milliseconds),
            p50_ms=nearest_rank_percentile(milliseconds, 50.0),
            p95_ms=nearest_rank_percentile(milliseconds, 95.0),
            p99_ms=nearest_rank_percentile(milliseconds, 99.0),
            peak_rss_mb=peak_rss_mb,
            peak_vram_mb=peak_vram_mb,
        )

    def to_dict(self) -> dict[str, float | int | str]:
        return {
            "scenario": self.scenario,
            "count": self.count,
            "total_seconds": self.total_seconds,
            "throughput_per_sec": self.throughput_per_sec,
            "mean_ms": self.mean_ms,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "peak_rss_mb": self.peak_rss_mb,
            "peak_vram_mb": self.peak_vram_mb,
        }


@dataclass(frozen=True)
class PerformanceBudget:
    name: str
    p50_ms_max: float | None = None
    p95_ms_max: float | None = None
    p99_ms_max: float | None = None
    peak_rss_mb_max: float | None = None
    peak_vram_mb_max: float | None = None
    throughput_min: float | None = None

    def to_dict(self) -> dict[str, float | str | None]:
        return {
            "name": self.name,
            "p50_ms_max": self.p50_ms_max,
            "p95_ms_max": self.p95_ms_max,
            "p99_ms_max": self.p99_ms_max,
            "peak_rss_mb_max": self.peak_rss_mb_max,
            "peak_vram_mb_max": self.peak_vram_mb_max,
            "throughput_min": self.throughput_min,
        }


@dataclass(frozen=True)
class BudgetBreach:
    scenario: str
    metric: str
    observed: float
    limit: float
    message: str

    def to_dict(self) -> dict[str, str | float]:
        return {
            "scenario": self.scenario,
            "metric": self.metric,
            "observed": self.observed,
            "limit": self.limit,
            "message": self.message,
        }


def compare_budget(
    summary: LatencyMemorySummary, budget: PerformanceBudget
) -> tuple[BudgetBreach, ...]:
    """Return every budget breach for one scenario."""
    breaches: list[BudgetBreach] = []
    checks: tuple[tuple[str, float, float | None, str], ...] = (
        ("p50_ms", summary.p50_ms, budget.p50_ms_max, "<="),
        ("p95_ms", summary.p95_ms, budget.p95_ms_max, "<="),
        ("p99_ms", summary.p99_ms, budget.p99_ms_max, "<="),
        ("peak_rss_mb", summary.peak_rss_mb, budget.peak_rss_mb_max, "<="),
        ("peak_vram_mb", summary.peak_vram_mb, budget.peak_vram_mb_max, "<="),
        ("throughput_per_sec", summary.throughput_per_sec, budget.throughput_min, ">="),
    )
    for metric, observed, limit, operator in checks:
        if limit is None:
            continue
        if operator == "<=" and observed > limit:
            breaches.append(
                BudgetBreach(
                    scenario=summary.scenario,
                    metric=metric,
                    observed=observed,
                    limit=limit,
                    message=f"{metric}={observed:.3f} exceeds {limit:.3f}",
                )
            )
        if operator == ">=" and observed < limit:
            breaches.append(
                BudgetBreach(
                    scenario=summary.scenario,
                    metric=metric,
                    observed=observed,
                    limit=limit,
                    message=f"{metric}={observed:.3f} is below {limit:.3f}",
                )
            )
    return tuple(breaches)


def tier_budgets(tier: int) -> dict[str, PerformanceBudget]:
    """Build the frozen per-tier budget table."""
    if tier not in {1, 2}:
        raise ValueError("tier must be 1 or 2")
    budgets: dict[str, PerformanceBudget] = {}
    for scenario, limits in TIMING_BUDGETS.items():
        budgets[scenario] = PerformanceBudget(
            name=scenario,
            p50_ms_max=limits.get("p50_ms"),
            p95_ms_max=limits.get("p95_ms"),
        )
    memory_limits = TIER1_BUDGETS if tier == 1 else TIER2_BUDGETS
    budgets["scan_frame_1080p"] = PerformanceBudget(
        name="scan_frame_1080p",
        p50_ms_max=TIMING_BUDGETS["scan_frame_1080p"]["p50_ms"],
        p95_ms_max=TIMING_BUDGETS["scan_frame_1080p"]["p95_ms"],
        peak_rss_mb_max=memory_limits["scan_peak_rss_mb"],
    )
    budgets["batch"] = PerformanceBudget(
        name="batch",
        peak_rss_mb_max=memory_limits["batch_peak_rss_mb"],
        peak_vram_mb_max=memory_limits["peak_vram_gb"] * 1024.0,
    )
    return budgets


@dataclass(frozen=True)
class ScanFlatnessResult:
    span_mb: float
    slope_mb_per_min: float
    peak_rss_mb: float
    breaches: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.breaches

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "span_mb": self.span_mb,
            "slope_mb_per_min": self.slope_mb_per_min,
            "peak_rss_mb": self.peak_rss_mb,
            "breaches": list(self.breaches),
        }


def scan_flatness_check(
    peaks_mb: Sequence[float],
    minutes: Sequence[float],
    *,
    max_span_mb: float = SCAN_FLATNESS_MAX_SPAN_MB,
    max_slope_mb_per_min: float = SCAN_FLATNESS_MAX_SLOPE_MB_PER_MIN,
    max_rss_mb: float = SCAN_LONG_RUN_MAX_RSS_MB,
) -> ScanFlatnessResult:
    """Check that long-run scan memory stays flat."""
    if not peaks_mb:
        raise ValueError("flatness check requires at least one peak sample")
    if len(peaks_mb) != len(minutes):
        raise ValueError("peaks and minutes must have equal length")
    if any(value < 0 for value in peaks_mb):
        raise ValueError("peak RSS values must be non-negative")
    span = max(peaks_mb) - min(peaks_mb)
    slope = linear_regression_slope(
        [float(value) for value in minutes], [float(value) for value in peaks_mb]
    )
    peak = max(peaks_mb)
    breaches: list[str] = []
    if span > max_span_mb:
        breaches.append(f"span_mb={span:.1f} exceeds {max_span_mb:.1f}")
    if abs(slope) > max_slope_mb_per_min:
        breaches.append(
            f"slope_mb_per_min={slope:.3f} exceeds {max_slope_mb_per_min:.3f}"
        )
    if peak > max_rss_mb:
        breaches.append(f"peak_rss_mb={peak:.1f} exceeds {max_rss_mb:.1f}")
    return ScanFlatnessResult(
        span_mb=span,
        slope_mb_per_min=slope,
        peak_rss_mb=peak,
        breaches=tuple(breaches),
    )


@dataclass(frozen=True)
class PerformanceRow:
    summary: LatencyMemorySummary
    breaches: tuple[BudgetBreach, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary.to_dict(),
            "breaches": [breach.to_dict() for breach in self.breaches],
        }


@dataclass(frozen=True)
class PerformanceReport:
    rows: tuple[PerformanceRow, ...]
    flatness: ScanFlatnessResult | None = None
    tier: int = 1

    @property
    def passed(self) -> bool:
        if any(row.breaches for row in self.rows):
            return False
        if self.flatness is not None and not self.flatness.passed:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "passed": self.passed,
            "rows": [row.to_dict() for row in self.rows],
            "flatness": self.flatness.to_dict() if self.flatness else None,
        }


def evaluate_performance(
    summaries: Mapping[str, LatencyMemorySummary] | Sequence[LatencyMemorySummary],
    budgets: Mapping[str, PerformanceBudget] | None = None,
    *,
    tier: int = 1,
    flatness: ScanFlatnessResult | None = None,
) -> PerformanceReport:
    """Compare summaries to budgets and build a performance report."""
    if isinstance(summaries, Mapping):
        summary_rows = list(summaries.values())
    else:
        summary_rows = list(summaries)
    active_budgets = budgets if budgets is not None else tier_budgets(tier)
    rows: list[PerformanceRow] = []
    for summary in summary_rows:
        budget = active_budgets.get(summary.scenario)
        breaches = compare_budget(summary, budget) if budget else ()
        rows.append(PerformanceRow(summary=summary, breaches=breaches))
    return PerformanceReport(
        rows=tuple(rows), flatness=flatness, tier=tier
    )
