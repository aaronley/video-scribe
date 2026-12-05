"""H4-A report assembly, hard-gate semantics and Markdown rendering."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any

from .constants import GATE_IDS, GATE_NAMES

REPORT_SCHEMA_VERSION = "h4a.report/1.0"


class GateStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class GateEvidence:
    """Evidence for a gate; a missing or unexecuted gate is never PASS."""

    gate_id: str
    executed: bool
    violations: int | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "executed": self.executed,
            "violations": self.violations,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class HardGateResult:
    gate_id: str
    name: str
    status: GateStatus
    evidence: dict[str, Any] | None = None
    message: str = ""

    def __post_init__(self) -> None:
        if self.status in {GateStatus.PASS, GateStatus.FAIL} and self.evidence is None:
            raise ValueError("PASS/FAIL gates require evidence")
        if self.status is GateStatus.BLOCKED and self.evidence is not None:
            raise ValueError("BLOCKED gates must not carry executed evidence")

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "name": self.name,
            "status": self.status.value,
            "evidence": self.evidence,
            "message": self.message,
        }


def evaluate_hard_gates(
    evidence: Mapping[str, GateEvidence],
    *,
    gate_ids: tuple[str, ...] = GATE_IDS,
) -> dict[str, HardGateResult]:
    """Evaluate G1..G10; missing or unexecuted evidence is BLOCKED."""
    results: dict[str, HardGateResult] = {}
    for gate_id in gate_ids:
        entry = evidence.get(gate_id)
        name = GATE_NAMES.get(gate_id, gate_id)
        if entry is None or not entry.executed or entry.violations is None:
            results[gate_id] = HardGateResult(
                gate_id=gate_id,
                name=name,
                status=GateStatus.BLOCKED,
                message="not executed in this lane; no PASS claim is made",
            )
            continue
        details = dict(entry.details)
        details["violations"] = entry.violations
        if entry.violations > 0:
            results[gate_id] = HardGateResult(
                gate_id=gate_id,
                name=name,
                status=GateStatus.FAIL,
                evidence=details,
                message=f"{entry.violations} violation(s) observed",
            )
        else:
            results[gate_id] = HardGateResult(
                gate_id=gate_id,
                name=name,
                status=GateStatus.PASS,
                evidence=details,
                message="zero violations observed",
            )
    return results


@dataclass(frozen=True)
class BenchmarkReport:
    dataset_id: str
    manifest_sha256: str
    hard_gates: dict[str, HardGateResult]
    detection: list[dict[str, Any]] = field(default_factory=list)
    fidelity: dict[str, Any] = field(default_factory=dict)
    performance: dict[str, Any] = field(default_factory=dict)
    h7: list[dict[str, Any]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    evaluator: dict[str, Any] | None = None
    spec_version: str = "1.1"
    git_sha: str = "unknown"
    profile: str = "smoke"
    environment: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    status: str = "ok"
    report_version: str = "1.0"

    def gate_counts(self) -> dict[str, int]:
        counts = {status.value: 0 for status in GateStatus}
        for result in self.hard_gates.values():
            counts[result.status.value] += 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": REPORT_SCHEMA_VERSION,
            "report_version": self.report_version,
            "spec_version": self.spec_version,
            "git_sha": self.git_sha,
            "manifest_sha256": self.manifest_sha256,
            "dataset_id": self.dataset_id,
            "profile": self.profile,
            "environment": dict(self.environment),
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "hard_gates": {
                gate_id: result.to_dict()
                for gate_id, result in sorted(self.hard_gates.items())
            },
            "gate_counts": self.gate_counts(),
            "detection": list(self.detection),
            "fidelity": dict(self.fidelity),
            "performance": dict(self.performance),
            "h7": list(self.h7),
            "failures": list(self.failures),
            "evaluator": self.evaluator,
        }


def _convert(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _convert(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _convert(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_convert(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    return value


def canonical_json(value: Any) -> str:
    """Stable JSON used for hashes and report output."""
    return json.dumps(
        _convert(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def write_report(report: BenchmarkReport, path: Path | str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(canonical_json(report), encoding="utf-8")
    return target


def render_markdown(report: BenchmarkReport) -> str:
    """Render a compact human-readable report."""
    lines = [
        f"# H4-A benchmark report: {report.dataset_id}",
        "",
        f"- status: **{report.status}**",
        f"- profile: `{report.profile}`",
        f"- spec version: `{report.spec_version}`",
        f"- manifest sha256: `{report.manifest_sha256}`",
        f"- git sha: `{report.git_sha}`",
        "",
        "## Hard gates",
        "",
        "| Gate | Name | Status | Detail |",
        "| --- | --- | --- | --- |",
    ]
    for gate_id, result in sorted(report.hard_gates.items()):
        detail = result.message.replace("|", "\\|")
        lines.append(
            f"| {gate_id} | {result.name} | {result.status.value} | {detail} |"
        )
    counts = report.gate_counts()
    lines.extend(
        [
            "",
            "Gate summary: "
            f"{counts['PASS']} PASS / {counts['FAIL']} FAIL / "
            f"{counts['BLOCKED']} BLOCKED.",
            "",
            "## Detection",
            "",
        ]
    )
    if report.detection:
        micro = report.detection[0].get("micro", {})
        lines.extend(
            [
                f"- recall_all: {micro.get('recall_all')}",
                f"- precision_det: {micro.get('precision_det')}",
                f"- fpr_all: {micro.get('fpr_all')}",
                f"- abstain_rate: {micro.get('abstain_rate')}",
                f"- residual leak rate: {micro.get('z1_residual_leak_rate')}",
                f"- canary leaks: {micro.get('canary_leak_count')}",
            ]
        )
    else:
        lines.append("- not executed")
    lines.extend(["", "## Fidelity", ""])
    fidelity_status = report.fidelity.get("status", "BLOCKED")
    lines.append(f"- status: **{fidelity_status}**")
    for breach in report.fidelity.get("breaches", []):
        lines.append(f"- breach: `{breach}`")
    lines.extend(["", "## Performance", ""])
    lines.append(f"- passed: {report.performance.get('passed', 'BLOCKED')}")
    lines.extend(["", "## H7 modes", ""])
    if report.h7:
        lines.extend(
            [
                "| Task | Mode | Wire bytes | Media bytes | Cost USD | Quality delta |",
                "| --- | --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in report.h7:
            lines.append(
                f"| {row.get('task_id')} | {row.get('mode')} | "
                f"{row.get('wire_bytes_sent')} | {row.get('media_bytes_sent')} | "
                f"{row.get('estimated_cost_usd')} | "
                f"{row.get('quality_delta_vs_A')} |"
            )
    else:
        lines.append("- not executed")
    lines.extend(["", "## Failures", ""])
    if report.failures:
        lines.extend(f"- {failure}" for failure in report.failures)
    else:
        lines.append("- none recorded")
    lines.append("")
    return "\n".join(lines)
