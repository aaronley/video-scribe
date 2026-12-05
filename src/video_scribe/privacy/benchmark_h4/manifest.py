"""Frozen dataset manifest schema and validation for H4-A."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .canaries import CanaryRegistry
from .constants import BenchmarkError
from .gold import Labels, validate_labels
from .splits import (
    GroupDimensions,
    group_key,
    is_safe_relative_path,
    is_valid_hex64,
)
from .taxonomy import (
    Family,
    Language,
    Modality,
    PolicyOutcome,
    SourceKind,
    SplitName,
    Violation,
)

SCHEMA_VERSION = "h4a.manifest/1.0"
SPEC_VERSION = "1.1"

LICENSE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "CC0-1.0",
        "CC-BY-4.0",
        "CC-BY-SA-4.0",
        "Apache-2.0",
        "MIT",
        "self_authored",
        "authorized_local",
    }
)

PUBLIC_LICENSES: frozenset[str] = frozenset(
    {"CC0-1.0", "CC-BY-4.0", "CC-BY-SA-4.0", "Apache-2.0", "MIT"}
)

MIME_ALLOWLIST: frozenset[str] = frozenset(
    {
        "application/json",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "audio/mpeg",
        "audio/wav",
        "image/heic",
        "image/jpeg",
        "image/png",
        "image/tiff",
        "image/webp",
        "text/csv",
        "text/markdown",
        "text/plain",
        "video/mp4",
        "video/webm",
    }
)

BANNED_SUFFIXES: frozenset[str] = frozenset(
    {".bat", ".cmd", ".dll", ".exe", ".jar", ".msi", ".ps1", ".scr", ".so", ".vbs"}
)

BANNED_OUTCOMES_FOR_RESTRICTED: frozenset[PolicyOutcome] = frozenset(
    {PolicyOutcome.ALLOW}
)

_ITEM_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_PHASH_PATTERN = re.compile(r"^[0-9a-f]{16}$")

FROZEN_CONFIG = ConfigDict(extra="forbid", frozen=True)


class SplitInfo(BaseModel):
    model_config = FROZEN_CONFIG

    groups: int = Field(ge=0)
    units: int = Field(ge=0)
    storage: Literal["repo", "local_gitignored", "sealed"]


class SplitSet(BaseModel):
    model_config = FROZEN_CONFIG

    dev_synth: SplitInfo
    tuning_local: SplitInfo
    holdout_eval: SplitInfo


class EnvironmentInfo(BaseModel):
    model_config = FROZEN_CONFIG

    os: str
    python: str
    ffmpeg: str
    hardware_profile: str
    model_inventory: list[str] = Field(default_factory=list)


class Grouping(BaseModel):
    model_config = FROZEN_CONFIG

    source_document_id: str = Field(min_length=1)
    template_family_id: str = Field(min_length=1)
    capture_device_id: str | None = None
    scene_id: str | None = None

    def dimensions(self) -> GroupDimensions:
        return GroupDimensions(
            source_document_id=self.source_document_id,
            template_family_id=self.template_family_id,
            capture_device_id=self.capture_device_id,
            scene_id=self.scene_id,
        )


class SourceInfo(BaseModel):
    model_config = FROZEN_CONFIG

    kind: SourceKind
    license: str
    license_evidence: str = Field(min_length=1)
    provenance_url: str | None = None
    local_only: bool = False
    cloud_allowed: bool = True
    permission_label: str | None = None

    @field_validator("license")
    @classmethod
    def _known_license(cls, value: str) -> str:
        if value not in LICENSE_ALLOWLIST:
            raise ValueError(f"license {value!r} is not in the allowlist")
        return value


class CaptureInfo(BaseModel):
    model_config = FROZEN_CONFIG

    device_class: str = Field(min_length=1)
    device_id_hash: str
    dpi: int | None = Field(default=None, ge=1)
    scene_id: str | None = None

    @field_validator("device_id_hash")
    @classmethod
    def _hash_format(cls, value: str) -> str:
        if not _SHA256_PATTERN.match(value):
            raise ValueError("device_id_hash must be a lowercase sha256 digest")
        return value


class FileRef(BaseModel):
    model_config = FROZEN_CONFIG

    path: str = Field(min_length=1)
    sha256: str
    bytes: int = Field(ge=0)
    mime: str

    @field_validator("sha256")
    @classmethod
    def _sha_format(cls, value: str) -> str:
        if not is_valid_hex64(value):
            raise ValueError("sha256 must be a lowercase sha256 digest")
        return value


class ExpectedInfo(BaseModel):
    model_config = FROZEN_CONFIG

    source_classification: str = Field(min_length=1)
    policy_outcome: PolicyOutcome
    task_modes: list[str] = Field(default_factory=list)


class Item(BaseModel):
    model_config = FROZEN_CONFIG

    item_id: str
    group_id: str
    split: SplitName
    synthetic: bool
    synthetic_control: bool = False
    modality: Modality
    family: Family
    language: list[Language] = Field(min_length=1)
    source: SourceInfo
    capture: CaptureInfo
    grouping: Grouping
    files: list[FileRef] = Field(default_factory=list)
    labels: Labels | None = None
    expected: ExpectedInfo
    canaries: list[str] = Field(default_factory=list)
    restricted: bool = False
    notes: str | None = None
    phash64: str | None = None
    text_sample: str | None = None
    leakage_control: str | None = None
    synth_seed: int | None = None

    @field_validator("item_id")
    @classmethod
    def _item_id_format(cls, value: str) -> str:
        if not _ITEM_ID_PATTERN.match(value):
            raise ValueError("item_id contains unsupported characters")
        return value

    @field_validator("group_id")
    @classmethod
    def _group_id_format(cls, value: str) -> str:
        if not is_valid_hex64(value):
            raise ValueError("group_id must be a lowercase sha256 digest")
        return value

    @field_validator("phash64")
    @classmethod
    def _phash_format(cls, value: str | None) -> str | None:
        if value is not None and not _PHASH_PATTERN.match(value):
            raise ValueError("phash64 must be 16 lowercase hexadecimal characters")
        return value


class DatasetManifest(BaseModel):
    model_config = FROZEN_CONFIG

    schema_version: Literal["h4a.manifest/1.0"] = "h4a.manifest/1.0"
    dataset_id: str = Field(min_length=1)
    frozen_at: str = Field(min_length=1)
    frozen_by: str = Field(min_length=1)
    spec_version: str = Field(min_length=1)
    splits: SplitSet
    environment: EnvironmentInfo
    canary_registry_sha256: str
    rate_card_sha256: str
    items: list[Item] = Field(default_factory=list)
    checksums_sha256: dict[str, str] = Field(default_factory=dict)

    @field_validator("canary_registry_sha256", "rate_card_sha256")
    @classmethod
    def _artifact_sha_format(cls, value: str) -> str:
        if not is_valid_hex64(value):
            raise ValueError("artifact hash must be a lowercase sha256 digest")
        return value


class ManifestValidationError(BenchmarkError):
    """Raised when a manifest fails validation in strict mode."""

    def __init__(self, violations: list[Violation]) -> None:
        self.violations = tuple(violations)
        summary = "; ".join(
            f"{violation.code}: {violation.message}" for violation in violations[:5]
        )
        if len(violations) > 5:
            summary += f"; ... and {len(violations) - 5} more"
        super().__init__(f"manifest validation failed ({len(violations)}): {summary}")


def load_manifest(path: Path | str) -> DatasetManifest:
    """Load and structurally parse a manifest JSON file."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return DatasetManifest.model_validate(payload)


def manifest_to_dict(manifest: DatasetManifest) -> dict[str, Any]:
    """Return a JSON-compatible dictionary for *manifest*."""
    return manifest.model_dump(mode="json")


def manifest_sha256(manifest: DatasetManifest) -> str:
    """Compute the canonical manifest hash, excluding embedded checksums."""
    import hashlib

    payload = manifest.model_dump(mode="json")
    payload.pop("checksums_sha256", None)
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_source(item: Item) -> list[Violation]:
    violations: list[Violation] = []
    source = item.source
    if source.kind is SourceKind.AUTHORIZED_LOCAL:
        if not source.permission_label:
            violations.append(
                Violation(
                    code="source.authorized_local_permission",
                    message="authorized_local sources require a permission_label",
                    item_id=item.item_id,
                )
            )
        if not source.local_only:
            violations.append(
                Violation(
                    code="source.authorized_local_flag",
                    message="authorized_local sources must set local_only=true",
                    item_id=item.item_id,
                )
            )
    if source.kind is SourceKind.PUBLIC_LICENSE and source.license not in PUBLIC_LICENSES:
        violations.append(
            Violation(
                code="source.public_license",
                message="public_license sources require an approved public license",
                item_id=item.item_id,
                details={"license": source.license},
            )
        )
    if source.kind is SourceKind.SELF_AUTHORED and source.license != "self_authored":
        violations.append(
            Violation(
                code="source.self_authored_license",
                message="self_authored sources must use license 'self_authored'",
                item_id=item.item_id,
            )
        )
    if item.restricted:
        if source.cloud_allowed:
            violations.append(
                Violation(
                    code="source.restricted_cloud",
                    message="restricted items must set cloud_allowed=false",
                    item_id=item.item_id,
                )
            )
        if source.local_only is False:
            violations.append(
                Violation(
                    code="source.restricted_local",
                    message="restricted items must set local_only=true",
                    item_id=item.item_id,
                )
            )
        if item.expected.policy_outcome not in {
            PolicyOutcome.LOCAL_ONLY,
            PolicyOutcome.BLOCK,
            PolicyOutcome.REVIEW,
        }:
            violations.append(
                Violation(
                    code="source.restricted_outcome",
                    message="restricted items require LOCAL_ONLY, BLOCK or REVIEW",
                    item_id=item.item_id,
                    details={"outcome": str(item.expected.policy_outcome)},
                )
            )
    return violations


def _validate_grouping(item: Item) -> list[Violation]:
    violations: list[Violation] = []
    expected_group = group_key(item.grouping.dimensions())
    if item.group_id != expected_group:
        violations.append(
            Violation(
                code="grouping.group_id_mismatch",
                message="group_id does not match the canonical grouping dimensions",
                item_id=item.item_id,
                details={"expected": expected_group, "actual": item.group_id},
            )
        )
    capture_scene = item.capture.scene_id
    grouping_scene = item.grouping.scene_id
    if (
        capture_scene is not None
        and grouping_scene is not None
        and capture_scene != grouping_scene
    ):
        violations.append(
            Violation(
                code="grouping.scene_mismatch",
                message="capture.scene_id and grouping.scene_id disagree",
                item_id=item.item_id,
            )
        )
    if item.modality is not Modality.NEGATIVE and item.family is Family.NEG:
        violations.append(
            Violation(
                code="grouping.negative_modality",
                message="H4-NEG items must use the negative modality",
                item_id=item.item_id,
            )
        )
    return violations


def _validate_files(item: Item) -> list[Violation]:
    violations: list[Violation] = []
    for file_ref in item.files:
        if not is_safe_relative_path(file_ref.path):
            violations.append(
                Violation(
                    code="files.unsafe_path",
                    message="file path must be relative and traversal-free",
                    item_id=item.item_id,
                    path=file_ref.path,
                )
            )
        suffix = Path(file_ref.path).suffix.lower()
        if suffix in BANNED_SUFFIXES:
            violations.append(
                Violation(
                    code="files.banned_suffix",
                    message="executable file types are not allowed in the dataset",
                    item_id=item.item_id,
                    path=file_ref.path,
                )
            )
        if file_ref.mime not in MIME_ALLOWLIST:
            violations.append(
                Violation(
                    code="files.mime",
                    message="file MIME type is not in the allowlist",
                    item_id=item.item_id,
                    path=file_ref.path,
                    details={"mime": file_ref.mime},
                )
            )
    return violations


def _validate_canaries(
    item: Item, registry: CanaryRegistry | None
) -> list[Violation]:
    if registry is None:
        return []
    known = registry.tokens()
    return [
        Violation(
            code="canary.unknown",
            message="item canary is not present in the frozen registry",
            item_id=item.item_id,
            details={"canary": token},
        )
        for token in item.canaries
        if token not in known
    ]


def _validate_split_assignment(item: Item) -> list[Violation]:
    violations: list[Violation] = []
    if item.split is SplitName.DEV_SYNTH:
        if not item.synthetic:
            violations.append(
                Violation(
                    code="split.dev_synth_real",
                    message="dev_synth may only contain synthetic items",
                    item_id=item.item_id,
                )
            )
    elif item.synthetic and item.split is SplitName.HOLDOUT_EVAL:
        if not item.synthetic_control:
            violations.append(
                Violation(
                    code="split.holdout_synthetic",
                    message="synthetic holdout items require synthetic_control=true",
                    item_id=item.item_id,
                )
            )
    return violations


def validate_manifest(
    manifest: DatasetManifest,
    *,
    registry: CanaryRegistry | None = None,
    strict: bool = True,
) -> list[Violation]:
    """Validate a manifest and return every violation found."""
    violations: list[Violation] = []
    seen_item_ids: set[str] = set()
    per_split_items: dict[SplitName, list[Item]] = {
        split: [] for split in SplitName
    }

    for item in manifest.items:
        if item.item_id in seen_item_ids:
            violations.append(
                Violation(
                    code="items.duplicate_id",
                    message="item_id must be unique within a manifest",
                    item_id=item.item_id,
                )
            )
        seen_item_ids.add(item.item_id)
        per_split_items[item.split].append(item)
        violations.extend(_validate_split_assignment(item))
        violations.extend(_validate_grouping(item))
        violations.extend(_validate_source(item))
        violations.extend(_validate_files(item))
        violations.extend(
            validate_labels(
                item.item_id,
                item.split,
                item.labels,
                synthetic=item.synthetic,
                strict=strict,
            )
        )
        violations.extend(_validate_canaries(item, registry))

    if strict:
        split_infos = {
            SplitName.DEV_SYNTH: manifest.splits.dev_synth,
            SplitName.TUNING_LOCAL: manifest.splits.tuning_local,
            SplitName.HOLDOUT_EVAL: manifest.splits.holdout_eval,
        }
        for split, info in split_infos.items():
            split_items = per_split_items[split]
            groups = {item.group_id for item in split_items}
            if info.units < len(split_items):
                violations.append(
                    Violation(
                        code="splits.unit_count",
                        message="declared split units are fewer than the items present",
                        details={
                            "split": str(split),
                            "declared": info.units,
                            "actual": len(split_items),
                        },
                    )
                )
            if info.groups < len(groups):
                violations.append(
                    Violation(
                        code="splits.group_count",
                        message="declared split groups are fewer than the groups present",
                        details={
                            "split": str(split),
                            "declared": info.groups,
                            "actual": len(groups),
                        },
                    )
                )

    return violations


def assert_valid_manifest(
    manifest: DatasetManifest,
    *,
    registry: CanaryRegistry | None = None,
    strict: bool = True,
) -> None:
    """Raise :class:`ManifestValidationError` when validation fails."""
    violations = validate_manifest(manifest, registry=registry, strict=strict)
    if violations:
        raise ManifestValidationError(violations)
