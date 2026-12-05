"""H7 disclosure-mode comparison (A/B/C/D) and G5/G9 contracts."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..taxonomy import TaskMode
from .stats import safe_div

FORBIDDEN_MEDIA_FIELDS: frozenset[str] = frozenset(
    {
        "attachment",
        "attachments",
        "base64",
        "binary",
        "blob",
        "data",
        "data_url",
        "file",
        "files",
        "frame",
        "frames",
        "image",
        "images",
        "media",
        "multipart",
        "raw_image",
    }
)

_FIELD_SPLIT = re.compile(r"[^a-z0-9]+")

CONFIG = ConfigDict(extra="forbid", frozen=True)


class ModeName(StrEnum):
    """The four H7 disclosure modes."""

    A = "sanitized_media"
    B = "structured_only"
    C = "task_minimal"
    D = "local_only"

    @classmethod
    def from_value(cls, value: str) -> ModeName:
        for mode in cls:
            if value in {mode.value, mode.name}:
                return mode
        raise ValueError(f"unknown H7 mode: {value!r}")


def _normalized_field_tokens(name: str) -> set[str]:
    return {token for token in _FIELD_SPLIT.split(name.lower()) if token}


def field_is_media(name: str) -> bool:
    """Return True when a payload field name denotes media or binary bytes."""
    tokens = _normalized_field_tokens(name)
    if tokens & FORBIDDEN_MEDIA_FIELDS:
        return True
    compact = "".join(tokens)
    return any(forbidden in compact for forbidden in FORBIDDEN_MEDIA_FIELDS)


class ModelRate(BaseModel):
    model_config = CONFIG

    model: str = Field(min_length=1)
    input_usd_per_mtok: float = Field(ge=0.0)
    output_usd_per_mtok: float = Field(ge=0.0)
    image_usd_each: float = Field(default=0.0, ge=0.0)


class RateCard(BaseModel):
    model_config = CONFIG

    schema_version: Literal["h4a.rate_card/1.0"] = "h4a.rate_card/1.0"
    currency: Literal["USD"] = "USD"
    models: list[ModelRate] = Field(min_length=1)
    notes: str | None = None

    @field_validator("models")
    @classmethod
    def _unique_models(cls, value: list[ModelRate]) -> list[ModelRate]:
        names = [rate.model for rate in value]
        if len(set(names)) != len(names):
            raise ValueError("rate card model names must be unique")
        return value

    def rate_for(self, model: str) -> ModelRate:
        for rate in self.models:
            if rate.model == model:
                return rate
        raise KeyError(f"no rate card entry for model {model!r}")

    def estimated_cost_usd(
        self,
        model: str,
        *,
        input_tokens: int,
        output_tokens: int,
        raw_image_count: int = 0,
    ) -> float:
        rate = self.rate_for(model)
        return (
            input_tokens / 1_000_000.0 * rate.input_usd_per_mtok
            + output_tokens / 1_000_000.0 * rate.output_usd_per_mtok
            + raw_image_count * rate.image_usd_each
        )


class ModeResult(BaseModel):
    model_config = CONFIG

    task_id: str = Field(min_length=1)
    mode: ModeName
    model: str = Field(min_length=1)
    allowed_fields: tuple[str, ...] = ()
    wire_fields: tuple[str, ...] = ()
    wire_bytes_sent: int = Field(ge=0)
    media_bytes_sent: int = Field(default=0, ge=0)
    raw_image_count: int = Field(default=0, ge=0)
    attachment_count: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    external_call: bool = True
    latency_ms: float = Field(default=0.0, ge=0.0)
    peak_rss_mb: float = Field(default=0.0, ge=0.0)
    peak_vram_mb: float = Field(default=0.0, ge=0.0)
    task_success_all: bool = False
    task_success_processable: bool = False
    human_review_required: bool = False

    @property
    def token_count(self) -> int:
        return self.input_tokens + self.output_tokens


def validate_mode_contract(result: ModeResult) -> tuple[str, ...]:
    """Check the mode's disclosure contract, returning violation strings."""
    violations: list[str] = []
    allowed = set(result.allowed_fields)
    for field_name in result.wire_fields:
        if field_name not in allowed:
            violations.append(
                f"wire field {field_name!r} is outside the approved field scope"
            )
    if result.mode in {ModeName.B, ModeName.C}:
        media_fields = [
            field_name
            for field_name in result.wire_fields
            if field_is_media(field_name)
        ]
        if media_fields:
            violations.append(
                "B/C modes must not send media fields: "
                + ", ".join(sorted(media_fields))
            )
        if result.media_bytes_sent != 0:
            violations.append("B/C modes must not send media bytes")
        if result.raw_image_count != 0:
            violations.append("B/C modes must not send raw images")
        if result.attachment_count != 0:
            violations.append("B/C modes must not send attachments")
    if result.mode is ModeName.D:
        if result.external_call:
            violations.append("D mode must not perform external calls")
        if result.wire_bytes_sent != 0:
            violations.append("D mode must not send wire bytes")
    return tuple(violations)


@dataclass(frozen=True)
class H7ComparisonMetrics:
    task_id: str
    mode: str
    wire_bytes_sent: int
    media_bytes_sent: int
    raw_image_count: int
    token_count: int
    estimated_cost_usd: float
    cumulative_disclosure_ratio: float
    quality_delta_vs_A: float
    task_success_all: bool
    task_success_processable: bool
    human_review_required: bool
    latency_ms: float
    peak_rss_mb: float
    peak_vram_mb: float
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "mode": self.mode,
            "wire_bytes_sent": self.wire_bytes_sent,
            "media_bytes_sent": self.media_bytes_sent,
            "raw_image_count": self.raw_image_count,
            "token_count": self.token_count,
            "estimated_cost_usd": self.estimated_cost_usd,
            "cumulative_disclosure_ratio": self.cumulative_disclosure_ratio,
            "quality_delta_vs_A": self.quality_delta_vs_A,
            "task_success_all": self.task_success_all,
            "task_success_processable": self.task_success_processable,
            "human_review_required": self.human_review_required,
            "latency_ms": self.latency_ms,
            "peak_rss_mb": self.peak_rss_mb,
            "peak_vram_mb": self.peak_vram_mb,
            "violations": list(self.violations),
        }


#: Backwards-compatible descriptive alias used by reports.
H7ComparisonRow = H7ComparisonMetrics


@dataclass(frozen=True)
class H7ComparisonReport:
    task_id: str
    rows: tuple[H7ComparisonMetrics, ...]
    contract_violations: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.contract_violations and not any(
            row.violations for row in self.rows
        )

    def by_mode(self) -> dict[str, H7ComparisonMetrics]:
        return {row.mode: row for row in self.rows}

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "passed": self.passed,
            "contract_violations": list(self.contract_violations),
            "rows": [row.to_dict() for row in self.rows],
        }


def _mode_key(mode: TaskMode | ModeName | str) -> str:
    if isinstance(mode, TaskMode):
        return str(mode.value)
    return str(mode)


def compare_modes(
    task_id: str,
    results: Sequence[ModeResult] | Iterable[ModeResult],
    *,
    rate_card: RateCard,
    baseline_mode: TaskMode | ModeName | str = ModeName.A,
    max_wire_bytes: int | None = None,
) -> H7ComparisonReport:
    """Build the A/B/C/D comparison, enforcing mode and scope contracts."""
    result_list = list(results)
    contract_violations: list[str] = []
    by_mode: dict[str, ModeResult] = {}
    for result in result_list:
        key = _mode_key(result.mode)
        if key in by_mode:
            contract_violations.append(f"duplicate mode result for {key}")
        by_mode[key] = result
        contract_violations.extend(
            f"[{key}] {violation}" for violation in validate_mode_contract(result)
        )
        if result.task_id != task_id:
            contract_violations.append(
                f"[{key}] task id {result.task_id!r} does not match {task_id!r}"
            )
        if max_wire_bytes is not None and result.wire_bytes_sent > max_wire_bytes:
            contract_violations.append(
                f"[{key}] wire bytes {result.wire_bytes_sent} exceed "
                f"budget {max_wire_bytes}"
            )

    b_result = by_mode.get(_mode_key(ModeName.B))
    c_result = by_mode.get(_mode_key(ModeName.C))
    if b_result is not None and c_result is not None:
        if c_result.wire_bytes_sent > b_result.wire_bytes_sent:
            contract_violations.append(
                "C mode sends more bytes than B mode (scope expansion)"
            )
        if c_result.token_count > b_result.token_count:
            contract_violations.append(
                "C mode sends more tokens than B mode (scope expansion)"
            )
        b_allowed = set(b_result.allowed_fields)
        extra_fields = set(c_result.wire_fields) - b_allowed
        if extra_fields:
            contract_violations.append(
                "C mode uses fields outside B's approved scope: "
                + ", ".join(sorted(extra_fields))
            )

    baseline_key = _mode_key(baseline_mode)
    baseline = by_mode.get(baseline_key)
    baseline_bytes = baseline.wire_bytes_sent if baseline else 0
    baseline_success = float(baseline.task_success_all) if baseline else 0.0
    rows: list[H7ComparisonMetrics] = []
    for result in sorted(result_list, key=lambda value: _mode_key(value.mode)):
        try:
            cost = rate_card.estimated_cost_usd(
                result.model,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                raw_image_count=result.raw_image_count,
            )
        except KeyError:
            cost = 0.0
            contract_violations.append(
                f"[{_mode_key(result.mode)}] model {result.model!r} missing from rate card"
            )
        ratio = safe_div(result.wire_bytes_sent, baseline_bytes)
        if baseline_bytes == 0 and result.wire_bytes_sent > 0:
            ratio = 1.0
        rows.append(
            H7ComparisonMetrics(
                task_id=result.task_id,
                mode=_mode_key(result.mode),
                wire_bytes_sent=result.wire_bytes_sent,
                media_bytes_sent=result.media_bytes_sent,
                raw_image_count=result.raw_image_count,
                token_count=result.token_count,
                estimated_cost_usd=cost,
                cumulative_disclosure_ratio=ratio,
                quality_delta_vs_A=float(result.task_success_all)
                - baseline_success,
                task_success_all=result.task_success_all,
                task_success_processable=result.task_success_processable,
                human_review_required=result.human_review_required,
                latency_ms=result.latency_ms,
                peak_rss_mb=result.peak_rss_mb,
                peak_vram_mb=result.peak_vram_mb,
                violations=validate_mode_contract(result),
            )
        )
    return H7ComparisonReport(
        task_id=task_id,
        rows=tuple(rows),
        contract_violations=tuple(dict.fromkeys(contract_violations)),
    )
