"""Sealed holdout access with evaluator independence attestation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..constants import BenchmarkError
from ..manifest import (
    DatasetManifest,
    assert_valid_manifest,
    load_manifest,
    manifest_sha256,
)
from ..report import canonical_json
from ..splits import SplitLeakageError, check_isolation
from ..taxonomy import SplitName


class HoldoutAccessError(BenchmarkError):
    """Raised when sealed holdout access is not authorised."""


class EvaluatorIndependenceError(HoldoutAccessError):
    """Raised when the evaluator also implemented an evaluated subsystem."""


class EvaluatorAttestation(BaseModel):
    """Signed statement of evaluator independence for H4-B."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evaluator_id: str = Field(min_length=1)
    implemented_subsystems: tuple[str, ...] = Field(min_length=1)
    evaluated_subsystems: tuple[str, ...] = Field(min_length=1)
    signed_at: str | None = None
    signature: str | None = None

    def _normalized(self, values: Sequence[str]) -> set[str]:
        return {value.strip().casefold() for value in values if value.strip()}

    def overlap(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                self._normalized(self.implemented_subsystems)
                & self._normalized(self.evaluated_subsystems)
            )
        )

    @model_validator(mode="after")
    def _require_independence(self) -> EvaluatorAttestation:
        if not self.evaluator_id.strip():
            raise ValueError("evaluator_id must not be whitespace-only")
        if any(not item.strip() for item in self.implemented_subsystems):
            raise ValueError("implemented_subsystems must not contain blank entries")
        if any(not item.strip() for item in self.evaluated_subsystems):
            raise ValueError("evaluated_subsystems must not contain blank entries")
        if self.overlap():
            raise ValueError(
                "evaluator implemented and evaluated the same subsystem: "
                + ", ".join(self.overlap())
            )
        return self


@dataclass(frozen=True)
class HoldoutRunReport:
    status: str
    evaluator_id: str
    item_count: int
    manifest_sha256: str
    isolation: dict[str, Any]
    consumed_marker: str | None = None
    environment: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "evaluator_id": self.evaluator_id,
            "item_count": self.item_count,
            "manifest_sha256": self.manifest_sha256,
            "isolation": dict(self.isolation),
            "consumed_marker": self.consumed_marker,
            "environment": dict(self.environment),
        }


def _resolve_attestation(
    attestation: EvaluatorAttestation | Mapping[str, Any],
) -> EvaluatorAttestation:
    if isinstance(attestation, EvaluatorAttestation):
        return attestation
    try:
        return EvaluatorAttestation.model_validate(attestation)
    except ValidationError as error:
        message = str(error)
        if "implemented and evaluated" in message:
            raise EvaluatorIndependenceError(message) from error
        raise HoldoutAccessError(
            f"invalid evaluator attestation: {message}"
        ) from error


def _manifest_isolation_splits(manifest: DatasetManifest) -> set[SplitName]:
    covered = {item.split for item in manifest.items}
    if not covered:
        lowered = manifest.dataset_id.lower()
        if "tuning" in lowered:
            covered.add(SplitName.TUNING_LOCAL)
        elif "dev" in lowered or "synth" in lowered:
            covered.add(SplitName.DEV_SYNTH)
    return covered


def _require_isolation_coverage(
    isolation_manifests: Sequence[DatasetManifest],
) -> None:
    if len(isolation_manifests) < 2:
        raise HoldoutAccessError(
            "holdout access requires both dev_synth and tuning_local isolation manifests"
        )
    covered: set[SplitName] = set()
    for manifest in isolation_manifests:
        covered.update(_manifest_isolation_splits(manifest))
    required = {SplitName.DEV_SYNTH, SplitName.TUNING_LOCAL}
    if not required.issubset(covered):
        missing = sorted(split.value for split in required - covered)
        raise HoldoutAccessError(
            "holdout access requires both dev_synth and tuning_local isolation manifests "
            f"(missing: {', '.join(missing)})"
        )


def run_holdout(
    manifest_path: Path | str,
    *,
    allow_holdout: bool = False,
    attestation: EvaluatorAttestation | Mapping[str, Any] | None = None,
    isolation_manifests: Sequence[DatasetManifest] = (),
    consumed_marker: Path | str | None = None,
) -> HoldoutRunReport:
    """Run a sealed holdout evaluation, refusing unapproved access."""
    if not allow_holdout:
        raise HoldoutAccessError(
            "sealed holdout access requires allow_holdout=True"
        )
    if attestation is None:
        raise HoldoutAccessError(
            "sealed holdout access requires an evaluator attestation"
        )
    resolved = _resolve_attestation(attestation)
    if resolved.overlap():
        raise EvaluatorIndependenceError(
            "evaluator implemented and evaluated the same subsystem: "
            + ", ".join(resolved.overlap())
        )
    _require_isolation_coverage(isolation_manifests)

    manifest = load_manifest(manifest_path)
    assert_valid_manifest(manifest)
    holdout_items = [
        item for item in manifest.items if item.split is SplitName.HOLDOUT_EVAL
    ]
    if not holdout_items:
        raise HoldoutAccessError("manifest contains no holdout_eval items")

    isolation = check_isolation([manifest, *isolation_manifests])
    if not isolation.ok:
        raise SplitLeakageError(isolation)

    marker_path: Path | None = None
    if consumed_marker is not None:
        marker_path = Path(consumed_marker)
        if marker_path.exists():
            raise HoldoutAccessError(
                f"holdout marker already consumed: {marker_path}"
            )
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(
            canonical_json(
                {
                    "evaluator_id": resolved.evaluator_id,
                    "consumed_at": datetime.now(UTC).isoformat(),
                    "manifest_sha256": manifest_sha256(manifest),
                }
            ),
            encoding="utf-8",
        )

    return HoldoutRunReport(
        status="ok",
        evaluator_id=resolved.evaluator_id,
        item_count=len(holdout_items),
        manifest_sha256=manifest_sha256(manifest),
        isolation=isolation.to_dict(),
        consumed_marker=str(marker_path) if marker_path is not None else None,
        environment={
            "evaluated_subsystems": list(resolved.evaluated_subsystems),
            "implemented_subsystems": list(resolved.implemented_subsystems),
        },
    )
