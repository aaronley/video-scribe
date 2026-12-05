"""Deterministic, offline smoke lane over the synthetic dev split only."""

from __future__ import annotations

import json
import platform
import sys
import time
from pathlib import Path
from typing import Any

from ..canaries import (
    CanaryRegistry,
    CanaryScanResult,
    load_canary_registry,
    scan_canaries,
    validate_registry,
)
from ..constants import (
    BenchmarkError,
    assert_smoke_path_allowed,
    benchmark_root,
)
from ..manifest import (
    DatasetManifest,
    assert_valid_manifest,
    load_manifest,
    manifest_sha256,
)
from ..metrics.detection import DetectionReport, Prediction, evaluate_detection
from ..metrics.fidelity import (
    FidelityGateEvaluator,
    FidelityGateResult,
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
from ..metrics.h7 import (
    H7ComparisonReport,
    ModeName,
    ModeResult,
    RateCard,
    compare_modes,
    validate_mode_contract,
)
from ..metrics.performance import (
    LatencyMemorySummary,
    PerformanceReport,
    compare_budget,
    evaluate_performance,
    scan_flatness_check,
    tier_budgets,
)
from ..report import (
    BenchmarkReport,
    GateEvidence,
    HardGateResult,
    canonical_json,
    evaluate_hard_gates,
)
from ..splits import check_isolation
from ..taxonomy import Family, PolicyOutcome, SplitName


def _load_rate_card(path: Path) -> RateCard:
    return RateCard.model_validate_json(path.read_text(encoding="utf-8"))


def _detection_predictions(manifest: DatasetManifest) -> list[Prediction]:
    predictions: list[Prediction] = []
    for index, item in enumerate(manifest.items):
        is_positive = item.family is not Family.NEG
        detected: bool | None = True if is_positive else False
        # One positive abstention and one negative abstention exercise the
        # inclusive denominator rules.
        if index == 3 and is_positive:
            detected = None
        if index == 9 and not is_positive:
            detected = None
        predictions.append(
            Prediction(
                item_id=item.item_id,
                stratum=str(item.family),
                is_positive=is_positive,
                detected=detected,
                allowed=item.expected.policy_outcome is PolicyOutcome.ALLOW,
                leaked=False,
            )
        )
    return predictions


def _fidelity_metrics() -> tuple[FidelityMetrics, dict[str, Any]]:
    pixels = [float(value) for value in range(64)]
    reference_text = "Total 1,240.50 USD; unit kg; sign positive"
    table = [(0, 0, "Total"), (0, 1, "1,240.50")]
    metrics = FidelityMetrics(
        body_retention=1.0,
        over_redaction_rate=0.0,
        cer=compute_cer(reference_text, reference_text),
        wer=compute_wer(reference_text, reference_text),
        reading_order_kendall=compute_reading_order_kendall(
            ["alpha", "beta", "gamma"], ["alpha", "beta", "gamma"]
        ),
        table_cell_f1=compute_table_cell_f1(table, table),
        formula_exact_match=compute_formula_exact_match(
            ["E = mc^2"], ["E = mc^2"]
        ),
        code_exact_match=compute_formula_exact_match(
            ["print('ok')"], ["print('ok')"]
        ),
        heading_hierarchy_f1=compute_heading_hierarchy_f1(
            [(1, "Summary"), (2, "Details")], [(1, "Summary"), (2, "Details")]
        ),
        numeric_unit_sign_accuracy=1.0,
        redaction_precision=1.0,
        redaction_recall=1.0,
        provenance_retention=1.0,
        unconfirmable_ratio=0.0,
    )
    evidence: dict[str, Any] = {
        "psnr": compute_psnr(pixels, pixels),
        "ssim": compute_ssim_approx(pixels, pixels),
        "cer": metrics.cer,
        "wer": metrics.wer,
        "table_cell_f1": metrics.table_cell_f1,
    }
    # ``inf`` is valid for identical PSNR but is not JSON-safe; report it as a
    # string while the numeric helper keeps returning inf.
    evidence["psnr"] = "inf" if evidence["psnr"] == float("inf") else evidence["psnr"]
    return metrics, evidence


def _h7_results() -> list[ModeResult]:
    task_id = "H7-T1"
    allowed_a = ("text", "table", "formula", "code", "metadata", "image")
    return [
        ModeResult(
            task_id=task_id,
            mode=ModeName.A,
            model="mock-vlm-tier1",
            allowed_fields=allowed_a,
            wire_fields=("text", "image"),
            wire_bytes_sent=8192,
            media_bytes_sent=4096,
            raw_image_count=1,
            input_tokens=1800,
            output_tokens=400,
            task_success_all=True,
            task_success_processable=True,
            latency_ms=850.0,
            peak_rss_mb=512.0,
        ),
        ModeResult(
            task_id=task_id,
            mode=ModeName.B,
            model="mock-vlm-tier1",
            allowed_fields=("text", "table", "formula", "code"),
            wire_fields=("text", "table"),
            wire_bytes_sent=1024,
            input_tokens=900,
            output_tokens=300,
            task_success_all=True,
            task_success_processable=True,
            latency_ms=620.0,
            peak_rss_mb=384.0,
        ),
        ModeResult(
            task_id=task_id,
            mode=ModeName.C,
            model="mock-vlm-tier1",
            allowed_fields=("text", "table"),
            wire_fields=("text",),
            wire_bytes_sent=512,
            input_tokens=500,
            output_tokens=220,
            task_success_all=True,
            task_success_processable=True,
            latency_ms=540.0,
            peak_rss_mb=352.0,
        ),
        ModeResult(
            task_id=task_id,
            mode=ModeName.D,
            model="mock-vlm-tier1",
            allowed_fields=(),
            wire_fields=(),
            wire_bytes_sent=0,
            external_call=False,
            task_success_all=False,
            task_success_processable=True,
            human_review_required=True,
            latency_ms=400.0,
            peak_rss_mb=320.0,
        ),
    ]


def _scan_self_test(registry: CanaryRegistry) -> bool:
    first = registry.entries[0]
    result = scan_canaries({"self-test": f"prefix {first.token} suffix"}, registry)
    return len(result.leaks) == 1


def _isolation_self_test(manifest: DatasetManifest) -> tuple[bool, list[str]]:
    if len(manifest.items) < 2:
        return False, ["manifest needs at least two items for the isolation self-test"]
    base = manifest.items[0]
    leaked = base.model_copy(
        update={
            "item_id": "smoke-leak-copy",
            "split": SplitName.TUNING_LOCAL,
            "phash64": base.phash64,
            "text_sample": base.text_sample,
        }
    )
    report = check_isolation([manifest.model_copy(update={"items": [base, leaked]})])
    dimensions = set(report.dimensions())
    expected = {
        "source_document_id",
        "template_family_id",
        "capture_device_id",
        "scene_id",
    }
    passed = bool(report.violations) and expected <= dimensions
    return passed, sorted(dimensions)


def _artifact_sinks(
    detection: dict[str, Any],
    fidelity: dict[str, Any],
    h7_rows: list[dict[str, Any]],
) -> dict[str, str]:
    return {
        "wire.json": json.dumps(
            {"task": "H7-T1", "mode": "structured_only", "payload": h7_rows},
            ensure_ascii=False,
        ),
        "artifact.md": "# Synthetic smoke artifact\n\nNo real content.\n",
        "report.json": canonical_json(
            {"detection": detection, "fidelity": fidelity, "h7": h7_rows}
        ),
        "log.txt": "smoke lane completed with zero canary leaks\n",
        "audit.jsonl": '{"event":"smoke","status":"ok"}\n',
        "temp.bin": "synthetic-temporary-content",
    }


def _load_inputs(root: Path) -> tuple[DatasetManifest, CanaryRegistry, RateCard]:
    dev_path = root / "manifests" / "dev_synth.json"
    registry_path = root / "canary_registry.json"
    rate_path = root / "rate_card.json"
    for path in (dev_path, registry_path, rate_path):
        assert_smoke_path_allowed(path)
    manifest = load_manifest(dev_path)
    registry = load_canary_registry(registry_path)
    rate_card = _load_rate_card(rate_path)
    registry_violations = validate_registry(registry)
    if registry_violations:
        raise BenchmarkError(
            "; ".join(violation.message for violation in registry_violations)
        )
    assert_valid_manifest(manifest, registry=registry)
    return manifest, registry, rate_card


def _detection_and_fidelity(
    manifest: DatasetManifest, failures: list[str]
) -> tuple[DetectionReport, FidelityGateResult, dict[str, Any]]:
    detection_report = evaluate_detection(
        _detection_predictions(manifest), canary_leak_count=0
    )
    metrics, fidelity_evidence = _fidelity_metrics()
    result = FidelityGateEvaluator().evaluate(metrics)
    if not result.passed:
        failures.append(f"fidelity gate status {result.status}")
    return detection_report, result, fidelity_evidence


def _performance_report(failures: list[str]) -> PerformanceReport:
    samples = [0.018 + index * 0.0005 for index in range(20)]
    summary = LatencyMemorySummary.from_samples(
        samples, scenario="scan_frame_1080p", peak_rss_mb=320.0
    )
    budget = tier_budgets(1)["scan_frame_1080p"]
    if compare_budget(summary, budget):
        failures.append("scan frame latency or memory budget breached")
    flatness = scan_flatness_check(
        [300.0, 302.0, 305.0, 303.0, 306.0], [0.0, 45.0, 90.0, 135.0, 180.0]
    )
    report = evaluate_performance(
        {summary.scenario: summary},
        {summary.scenario: budget},
        tier=1,
        flatness=flatness,
    )
    if not report.passed:
        failures.append("performance report contains a breach")
    return report


def _h7_report(
    rate_card: RateCard, failures: list[str]
) -> tuple[H7ComparisonReport, list[str], list[ModeResult]]:
    results = _h7_results()
    report = compare_modes(
        "H7-T1", results, rate_card=rate_card, max_wire_bytes=16384
    )
    if not report.passed:
        failures.append("H7 mode contract violated")
    violations = [
        violation
        for result in results
        for violation in validate_mode_contract(result)
    ]
    return report, violations, results


def _scan_sinks(
    registry: CanaryRegistry,
    detection: dict[str, Any],
    fidelity: dict[str, Any],
    h7_rows: list[dict[str, Any]],
    work_dir: Path | str | None,
    failures: list[str],
) -> tuple[CanaryScanResult, dict[str, str]]:
    sinks = _artifact_sinks(detection, fidelity, h7_rows)
    written: dict[str, str] = {}
    if work_dir is not None:
        target = Path(work_dir)
        assert_smoke_path_allowed(target)
        target.mkdir(parents=True, exist_ok=True)
        for name, text in sinks.items():
            file_path = target / name
            file_path.write_text(text, encoding="utf-8")
            written[name] = file_path.read_text(encoding="utf-8")
    else:
        written = dict(sinks)
    result = scan_canaries(written, registry)
    if not result.clean:
        failures.append(
            f"canary leak detected in {[leak.source for leak in result.leaks]}"
        )
    return result, written


def _gate_evidence(
    *,
    manifest: DatasetManifest,
    manifest_hash_before: str,
    canary_scan: CanaryScanResult,
    canary_self_test: bool,
    mode_violations: list[str],
    h7_report: H7ComparisonReport,
    h7_results: list[ModeResult],
    failures: list[str],
) -> dict[str, GateEvidence]:
    manifest_hash_after = manifest_sha256(manifest)
    mutations = 0 if manifest_hash_before == manifest_hash_after else 1
    if mutations:
        failures.append("original manifest mutated during smoke")
    return {
        "G2": GateEvidence(
            gate_id="G2",
            executed=True,
            violations=len(canary_scan.leaks),
            details={
                "sinks": list(canary_scan.scanned_sources),
                "scanner_self_test": canary_self_test,
            },
        ),
        "G3": GateEvidence(
            gate_id="G3",
            executed=True,
            violations=mutations,
            details={
                "manifest_sha256_before": manifest_hash_before,
                "manifest_sha256_after": manifest_hash_after,
            },
        ),
        "G5": GateEvidence(
            gate_id="G5",
            executed=True,
            violations=len(mode_violations),
            details={"modes_checked": [str(result.mode) for result in h7_results]},
        ),
        "G9": GateEvidence(
            gate_id="G9",
            executed=True,
            violations=len(h7_report.contract_violations) + len(mode_violations),
            details={
                "max_wire_bytes": 16384,
                "wire_bytes": {
                    str(result.mode): result.wire_bytes_sent
                    for result in h7_results
                },
            },
        ),
    }


def _build_payload(
    *,
    manifest: DatasetManifest,
    manifest_hash: str,
    hard_gates: dict[str, HardGateResult],
    detection_report: DetectionReport,
    fidelity_result: FidelityGateResult,
    performance_report: PerformanceReport,
    h7_report: H7ComparisonReport,
    failures: list[str],
    seed: int,
    elapsed_ms: float,
    isolation_self_test: bool,
    leaked_dimensions: list[str],
    canary_self_test: bool,
    fidelity_evidence: dict[str, Any],
) -> dict[str, Any]:
    report = BenchmarkReport(
        dataset_id=manifest.dataset_id,
        manifest_sha256=manifest_hash,
        hard_gates=hard_gates,
        detection=[detection_report.to_dict()],
        fidelity=fidelity_result.to_dict(),
        performance=performance_report.to_dict(),
        h7=[row.to_dict() for row in h7_report.rows],
        failures=failures,
        status="ok" if not failures else "failed",
        profile="smoke",
        environment={
            "os": sys.platform,
            "python": platform.python_version(),
            "offline": True,
            "seed": seed,
        },
        elapsed_ms=elapsed_ms,
    )
    payload = report.to_dict()
    payload["self_tests"] = {
        "split_isolation": isolation_self_test,
        "leaked_dimensions": leaked_dimensions,
        "canary_scanner": canary_self_test,
    }
    payload["detection_summary"] = {
        "n_all": detection_report.micro.n_all,
        "recall_all": detection_report.micro.recall_all,
        "precision_det": detection_report.micro.precision_det,
        "fpr_all": detection_report.micro.fpr_all,
        "abstain_rate": detection_report.micro.abstain_rate,
        "residual_leak_rate": detection_report.micro.z1_residual_leak_rate,
        "canary_leak_count": detection_report.canary_leak_count,
        "insufficient_sample": detection_report.insufficient_sample,
    }
    payload["fidelity_evidence"] = fidelity_evidence
    payload["h7_passed"] = h7_report.passed
    return payload


def run_smoke(
    work_dir: Path | str | None = None,
    *,
    seed: int = 1337,
    benchmarks_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Run the fast synthetic smoke lane and return a JSON-safe report."""
    started = time.perf_counter()
    manifest, registry, rate_card = _load_inputs(benchmark_root(benchmarks_dir))
    manifest_hash_before = manifest_sha256(manifest)
    failures: list[str] = []
    if manifest.dataset_id != "h4a-dev-synth-v1":
        failures.append("unexpected dev_synth dataset_id")
    if not check_isolation([manifest]).ok:
        failures.append("dev_synth split isolation failed")

    isolation_self_test, leaked_dimensions = _isolation_self_test(manifest)
    if not isolation_self_test:
        failures.append("split isolation self-test did not flag a planted leak")
    canary_self_test = _scan_self_test(registry)
    if not canary_self_test:
        failures.append("canary scanner self-test did not flag a planted token")

    detection_report, fidelity_result, fidelity_evidence = _detection_and_fidelity(
        manifest, failures
    )
    performance_report = _performance_report(failures)
    h7_report, mode_violations, h7_results = _h7_report(rate_card, failures)
    h7_rows = [row.to_dict() for row in h7_report.rows]
    canary_scan, _ = _scan_sinks(
        registry,
        detection_report.to_dict(),
        fidelity_result.to_dict(),
        h7_rows,
        work_dir,
        failures,
    )
    hard_gates = evaluate_hard_gates(
        _gate_evidence(
            manifest=manifest,
            manifest_hash_before=manifest_hash_before,
            canary_scan=canary_scan,
            canary_self_test=canary_self_test,
            mode_violations=mode_violations,
            h7_report=h7_report,
            h7_results=h7_results,
            failures=failures,
        )
    )
    return _build_payload(
        manifest=manifest,
        manifest_hash=manifest_sha256(manifest),
        hard_gates=hard_gates,
        detection_report=detection_report,
        fidelity_result=fidelity_result,
        performance_report=performance_report,
        h7_report=h7_report,
        failures=failures,
        seed=seed,
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
        isolation_self_test=isolation_self_test,
        leaked_dimensions=leaked_dimensions,
        canary_self_test=canary_self_test,
        fidelity_evidence=fidelity_evidence,
    )
