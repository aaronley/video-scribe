"""Statistical, detection, fidelity, performance and H7 metric tests."""

from __future__ import annotations

import math

import pytest

from video_scribe.privacy.benchmark_h4.metrics.detection import (
    DetectionCounts,
    Prediction,
    compute_detection_metrics,
    evaluate_detection,
)
from video_scribe.privacy.benchmark_h4.metrics.fidelity import (
    FidelityGateEvaluator,
    FidelityMetrics,
    compute_cer,
    compute_formula_exact_match,
    compute_heading_hierarchy_f1,
    compute_psnr,
    compute_reading_order_kendall,
    compute_ssim_approx,
    compute_table_cell_f1,
    compute_wer,
)
from video_scribe.privacy.benchmark_h4.metrics.h7 import (
    ModelRate,
    ModeName,
    ModeResult,
    RateCard,
    compare_modes,
    validate_mode_contract,
)
from video_scribe.privacy.benchmark_h4.metrics.performance import (
    LatencyMemorySummary,
    PerformanceBudget,
    compare_budget,
    evaluate_performance,
    scan_flatness_check,
    tier_budgets,
)
from video_scribe.privacy.benchmark_h4.metrics.stats import (
    cohen_kappa,
    nearest_rank_percentile,
    paired_bootstrap_ci,
    percentile_summary,
    rule_of_three,
    wilson_ci,
)
from video_scribe.privacy.benchmark_h4.taxonomy import PolicyOutcome


def _passing_metrics() -> FidelityMetrics:
    return FidelityMetrics(
        body_retention=1.0,
        over_redaction_rate=0.0,
        cer=0.0,
        wer=0.0,
        reading_order_kendall=0.0,
        table_cell_f1=1.0,
        formula_exact_match=1.0,
        code_exact_match=1.0,
        heading_hierarchy_f1=1.0,
        numeric_unit_sign_accuracy=1.0,
        redaction_precision=1.0,
        redaction_recall=1.0,
        provenance_retention=1.0,
        unconfirmable_ratio=0.0,
    )


def _wide_predictions() -> list[Prediction]:
    predictions: list[Prediction] = []
    for index in range(40):
        predictions.append(
            Prediction(item_id=f"tp-{index}", is_positive=True, detected=True)
        )
    for index in range(5):
        predictions.append(
            Prediction(item_id=f"fn-{index}", is_positive=True, detected=False)
        )
    for index in range(3):
        predictions.append(
            Prediction(item_id=f"abstain-pos-{index}", is_positive=True, detected=None)
        )
    for index in range(2):
        predictions.append(
            Prediction(item_id=f"error-pos-{index}", is_positive=True, error=True)
        )
    for index in range(4):
        predictions.append(
            Prediction(item_id=f"fp-{index}", is_positive=False, detected=True)
        )
    for index in range(40):
        predictions.append(
            Prediction(item_id=f"tn-{index}", is_positive=False, detected=False)
        )
    for index in range(4):
        predictions.append(
            Prediction(item_id=f"abstain-neg-{index}", is_positive=False, detected=None)
        )
    for index in range(2):
        predictions.append(
            Prediction(item_id=f"error-neg-{index}", is_positive=False, error=True)
        )
    return predictions


def _mode_result(mode: ModeName, **overrides) -> ModeResult:
    defaults = {
        "task_id": "H7-T1",
        "mode": mode,
        "model": "mock",
        "allowed_fields": ("text", "image"),
        "wire_fields": ("text",),
        "wire_bytes_sent": 100,
        "input_tokens": 1000,
        "output_tokens": 200,
    }
    defaults.update(overrides)
    return ModeResult(**defaults)


def test_wilson_interval_matches_reference_value() -> None:
    lower, upper = wilson_ci(50, 100)
    assert lower == pytest.approx(0.4038, abs=1e-4)
    assert upper == pytest.approx(0.5962, abs=1e-4)
    zero_lower, zero_upper = wilson_ci(0, 10)
    assert zero_lower == 0.0
    assert zero_upper == pytest.approx(0.2775, abs=1e-4)
    assert wilson_ci(0, 0) == (0.0, 1.0)


def test_rule_of_three_and_percentiles() -> None:
    assert rule_of_three(200) == pytest.approx(0.015)
    assert rule_of_three(0) == 1.0
    values = list(range(1, 101))
    assert nearest_rank_percentile(values, 50) == 50
    assert nearest_rank_percentile(values, 95) == 95
    assert nearest_rank_percentile(values, 99) == 99
    summary = percentile_summary([1.0, 2.0, 3.0, 4.0])
    assert summary.count == 4
    assert summary.p50 == 2.0
    assert summary.p95 == 4.0


def test_paired_bootstrap_is_deterministic() -> None:
    baseline = [1.0, 2.0, 3.0, 4.0, 5.0]
    candidate = [2.0, 3.0, 4.0, 5.0, 6.0]
    first = paired_bootstrap_ci(baseline, candidate, seed=7, resamples=200)
    second = paired_bootstrap_ci(baseline, candidate, seed=7, resamples=200)
    assert first == second
    assert first.observed_delta == pytest.approx(1.0)
    assert first.lower == pytest.approx(1.0)
    assert first.upper == pytest.approx(1.0)


def test_cohen_kappa_perfect_agreement() -> None:
    assert cohen_kappa(["a", "b", "a"], ["a", "b", "a"]) == 1.0
    assert cohen_kappa(["a", "b"], ["b", "a"]) < 0.0


def test_detection_rates_keep_abstain_and_error_in_denominators() -> None:
    report = evaluate_detection(_wide_predictions())
    metrics = report.micro
    assert metrics.n_all == 100
    assert metrics.recall_all == pytest.approx(40 / 50)
    assert metrics.recall_det == pytest.approx(40 / 45)
    assert metrics.fpr_all == pytest.approx(10 / 50)
    assert metrics.fpr_det == pytest.approx(4 / 44)
    assert metrics.abstain_rate == pytest.approx(7 / 100)
    assert metrics.error_rate == pytest.approx(4 / 100)
    assert metrics.unverified_rate == pytest.approx(11 / 100)
    assert metrics.fnr_all == pytest.approx(0.2)
    assert metrics.insufficient_sample is False
    assert metrics.z1_gate_pass is True
    assert metrics.canary_gate_pass is True


def test_detection_residual_leak_and_canary_gates() -> None:
    predictions = [
        Prediction(item_id="allow-1", detected=True, allowed=True, leaked=True),
        Prediction(item_id="allow-2", detected=True, allowed=True, leaked=False),
        Prediction(item_id="block-1", detected=True, allowed=False, leaked=True),
    ]
    metrics = compute_detection_metrics(
        DetectionCounts.from_predictions(predictions), canary_leak_count=1
    )
    assert metrics.z1_residual_leak_rate == pytest.approx(0.5)
    assert metrics.z1_gate_pass is False
    assert metrics.canary_gate_pass is False


def test_detection_insufficient_sample_and_zero_denominators() -> None:
    report = evaluate_detection(
        [Prediction(item_id="one", is_positive=False, detected=False)]
    )
    assert report.micro.insufficient_sample is True
    assert report.micro.precision_det == 0.0
    assert report.micro.recall_all == 0.0
    assert report.macro["recall_all"] is None


def test_fidelity_helper_functions() -> None:
    assert compute_cer("kitten", "sitting") == pytest.approx(3 / 6)
    assert compute_wer("a b c", "a x c") == pytest.approx(1 / 3)
    assert math.isinf(compute_psnr([10.0, 10.0], [10.0, 10.0]))
    assert compute_psnr([0.0, 0.0], [1.0, 1.0]) == pytest.approx(48.1308, abs=1e-4)
    assert compute_ssim_approx([10.0, 10.0], [10.0, 10.0]) == 1.0
    assert compute_table_cell_f1(
        [(0, 0, "a")], [(0, 0, "a"), (0, 1, "b")]
    ) == pytest.approx(2 / 3)
    assert compute_formula_exact_match(["x"], ["x", "y"]) == pytest.approx(2 / 3)
    assert compute_heading_hierarchy_f1(
        [(1, "A"), (2, "B")], [(1, "A")]
    ) == pytest.approx(2 / 3)
    assert compute_reading_order_kendall(
        ["a", "b", "c"], ["a", "c", "b"]
    ) == pytest.approx(1 / 3)


def test_fidelity_gate_pass_and_rollback() -> None:
    evaluator = FidelityGateEvaluator()
    passed = evaluator.evaluate(_passing_metrics())
    assert passed.status == "PASS"
    assert passed.rollback_required is False

    breached = evaluator.evaluate(
        _passing_metrics().__class__(**{**_passing_metrics().to_dict(), "cer": 0.2})
    )
    assert breached.status == "FAIL"
    assert breached.rollback_required is True
    assert breached.recommended_outcome is PolicyOutcome.LOCAL_ONLY
    assert breached.breaches


def test_fidelity_gate_marks_missing_metrics_unverified() -> None:
    result = FidelityGateEvaluator().evaluate(FidelityMetrics())
    assert result.status == "UNVERIFIED"
    assert result.rollback_required is False
    assert result.recommended_outcome is PolicyOutcome.REVIEW
    assert result.missing


def test_latency_summary_and_budget_breaches() -> None:
    summary = LatencyMemorySummary.from_samples(
        [0.01, 0.02, 0.03, 0.04],
        scenario="scan_frame_1080p",
        peak_rss_mb=900.0,
        total_seconds=1.0,
    )
    assert summary.p50_ms == pytest.approx(20.0)
    assert summary.p95_ms == pytest.approx(40.0)
    assert summary.throughput_per_sec == pytest.approx(4.0)
    budget = PerformanceBudget(
        name="scan_frame_1080p", p95_ms_max=30.0, peak_rss_mb_max=700.0
    )
    breaches = compare_budget(summary, budget)
    assert {breach.metric for breach in breaches} == {"p95_ms", "peak_rss_mb"}


def test_performance_report_and_scan_flatness() -> None:
    summary = LatencyMemorySummary.from_samples(
        [0.01, 0.012], scenario="scan_frame_1080p", peak_rss_mb=320.0
    )
    budgets = {"scan_frame_1080p": tier_budgets(1)["scan_frame_1080p"]}
    flatness = scan_flatness_check(
        [300.0, 302.0, 305.0], [0.0, 90.0, 180.0]
    )
    report = evaluate_performance(
        {summary.scenario: summary}, budgets, tier=1, flatness=flatness
    )
    assert report.passed is True
    assert report.to_dict()["rows"]

    worst = scan_flatness_check([100.0, 300.0, 320.0], [0.0, 60.0, 120.0])
    assert worst.passed is False
    assert len(worst.breaches) >= 2


def test_h7_mode_contracts_and_comparison() -> None:
    rate_card = RateCard(
        models=[
            ModelRate(
                model="mock",
                input_usd_per_mtok=2.0,
                output_usd_per_mtok=6.0,
                image_usd_each=0.5,
            )
        ]
    )
    assert rate_card.estimated_cost_usd(
        "mock", input_tokens=1_000_000, output_tokens=1_000_000, raw_image_count=2
    ) == pytest.approx(9.0)

    leaking = _mode_result(
        ModeName.B,
        wire_fields=("text", "page_image"),
        media_bytes_sent=2048,
        raw_image_count=1,
    )
    violations = validate_mode_contract(leaking)
    assert any("media fields" in violation for violation in violations)
    assert any("media bytes" in violation for violation in violations)
    assert any("raw images" in violation for violation in violations)

    results = [
        _mode_result(
            ModeName.A,
            wire_bytes_sent=1000,
            media_bytes_sent=500,
            raw_image_count=1,
            task_success_all=True,
        ),
        _mode_result(ModeName.B, allowed_fields=("text",), wire_bytes_sent=200),
        _mode_result(ModeName.C, allowed_fields=("text",), wire_bytes_sent=100),
        _mode_result(
            ModeName.D,
            allowed_fields=(),
            wire_fields=(),
            wire_bytes_sent=0,
            external_call=False,
            task_success_all=False,
            human_review_required=True,
        ),
    ]
    report = compare_modes("H7-T1", results, rate_card=rate_card, max_wire_bytes=2000)
    assert report.passed is True
    rows = report.by_mode()
    assert rows["sanitized_media"].cumulative_disclosure_ratio == pytest.approx(1.0)
    assert rows["structured_only"].cumulative_disclosure_ratio == pytest.approx(0.2)
    assert rows["task_minimal"].cumulative_disclosure_ratio == pytest.approx(0.1)
    assert rows["local_only"].quality_delta_vs_A == pytest.approx(-1.0)
    assert rows["sanitized_media"].estimated_cost_usd > 0.0


def test_h7_rejects_expanding_c_scope() -> None:
    rate_card = RateCard(
        models=[
            ModelRate(
                model="mock",
                input_usd_per_mtok=1.0,
                output_usd_per_mtok=1.0,
            )
        ]
    )
    results = [
        _mode_result(ModeName.A, wire_bytes_sent=1000),
        _mode_result(ModeName.B, allowed_fields=("text",), wire_bytes_sent=200),
        _mode_result(
            ModeName.C,
            allowed_fields=("text", "table"),
            wire_fields=("text", "table"),
            wire_bytes_sent=400,
        ),
    ]
    report = compare_modes("H7-T1", results, rate_card=rate_card)
    assert report.passed is False
    assert any("scope expansion" in violation for violation in report.contract_violations)
