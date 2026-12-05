"""Group-level split assignment and FR-03 leakage detection.

A differing composite group hash is never sufficient evidence of isolation:
each grouping dimension is compared independently across splits, and
deterministic near-duplicate checks cover perceptual hashes and text.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .constants import (
    PHASH_HAMMING_MAX,
    TEXT_JACCARD_THRESHOLD,
    TEXT_SHINGLE_SIZE,
)
from .taxonomy import SplitName, Violation

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .manifest import DatasetManifest, Item

_WHITESPACE = re.compile(r"\s+")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX16 = re.compile(r"^[0-9a-f]{16}$")


@dataclass(frozen=True)
class GroupDimensions:
    """The four independent FR-03 grouping dimensions."""

    source_document_id: str
    template_family_id: str
    capture_device_id: str | None = None
    scene_id: str | None = None


def group_key(dimensions: GroupDimensions) -> str:
    """Return the deterministic composite group hash.

    The design order is source, device, template, scene.  The hash is only a
    convenience key; isolation is always asserted per dimension.
    """
    raw = "|".join(
        (
            dimensions.source_document_id,
            dimensions.capture_device_id or "",
            dimensions.template_family_id,
            dimensions.scene_id or "",
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def hamming_distance_hex(left: str, right: str) -> int:
    """Return the bit distance between two 16-character hexadecimal hashes."""
    if not _HEX16.match(left) or not _HEX16.match(right):
        raise ValueError("phash values must be 16 lowercase hexadecimal characters")
    return (int(left, 16) ^ int(right, 16)).bit_count()


def normalize_text(text: str) -> str:
    """Lowercase and collapse whitespace before shingling."""
    return _WHITESPACE.sub(" ", text.strip().lower())


def shingles(text: str, size: int = TEXT_SHINGLE_SIZE) -> set[str]:
    """Return the character *size*-grams of normalized text."""
    if size < 1:
        raise ValueError("shingle size must be positive")
    normalized = normalize_text(text)
    if not normalized:
        return set()
    if len(normalized) <= size:
        return {normalized}
    return {normalized[index : index + size] for index in range(len(normalized) - size + 1)}


def text_5gram_jaccard(left: str, right: str, *, size: int = TEXT_SHINGLE_SIZE) -> float:
    """Return the Jaccard similarity of two texts' character n-grams."""
    left_shingles = shingles(left, size)
    right_shingles = shingles(right, size)
    if not left_shingles and not right_shingles:
        return 1.0
    if not left_shingles or not right_shingles:
        return 0.0
    union = left_shingles | right_shingles
    return len(left_shingles & right_shingles) / len(union)


@dataclass(frozen=True)
class SplitPolicy:
    """Frozen FR-03 thresholds used by the isolation checker."""

    phash_hamming_max: int = PHASH_HAMMING_MAX
    text_jaccard_threshold: float = TEXT_JACCARD_THRESHOLD
    near_duplicate_checks: bool = True
    text_shingle_size: int = TEXT_SHINGLE_SIZE

    def to_dict(self) -> dict[str, Any]:
        return {
            "phash_hamming_max": self.phash_hamming_max,
            "text_jaccard_threshold": self.text_jaccard_threshold,
            "near_duplicate_checks": self.near_duplicate_checks,
            "text_shingle_size": self.text_shingle_size,
        }


@dataclass(frozen=True)
class SplitViolation:
    """One cross-split leakage finding."""

    code: str
    dimension: str
    item_a: str
    item_b: str
    split_a: str
    split_b: str
    detail: str
    values: tuple[str, str] = ("", "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "dimension": self.dimension,
            "item_a": self.item_a,
            "item_b": self.item_b,
            "split_a": self.split_a,
            "split_b": self.split_b,
            "detail": self.detail,
            "values": list(self.values),
        }

    def as_violation(self) -> Violation:
        return Violation(
            code=self.code,
            message=self.detail,
            item_id=self.item_a,
            details={
                "dimension": self.dimension,
                "item_b": self.item_b,
                "split_a": self.split_a,
                "split_b": self.split_b,
            },
        )


@dataclass(frozen=True)
class SplitIsolationReport:
    """Structured result of an FR-03 isolation check."""

    checked_items: int
    splits: tuple[str, ...]
    violations: tuple[SplitViolation, ...] = ()
    policy: SplitPolicy = field(default_factory=SplitPolicy)

    @property
    def ok(self) -> bool:
        return not self.violations

    @property
    def checked_pairs(self) -> int:
        return self.checked_items * (self.checked_items - 1) // 2

    def dimensions(self) -> tuple[str, ...]:
        return tuple(sorted({violation.dimension for violation in self.violations}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked_items": self.checked_items,
            "checked_pairs": self.checked_pairs,
            "splits": list(self.splits),
            "policy": self.policy.to_dict(),
            "violations": [violation.to_dict() for violation in self.violations],
            "violated_dimensions": list(self.dimensions()),
        }


class SplitLeakageError(Exception):
    """Raised in strict mode when cross-split leakage is detected."""

    def __init__(self, report: SplitIsolationReport) -> None:
        self.report = report
        dimensions = ", ".join(report.dimensions()) or "unknown"
        super().__init__(
            f"FR-03 split leakage detected in {dimensions} "
            f"({len(report.violations)} violations)"
        )


def _indexed_items(
    manifests: Sequence[DatasetManifest],
) -> list[tuple[str, Item]]:
    return [
        (str(item.split), item)
        for manifest in manifests
        for item in manifest.items
    ]


def _add(
    violations: list[SplitViolation],
    *,
    code: str,
    dimension: str,
    item_a: Item,
    item_b: Item,
    detail: str,
    values: tuple[str, str] = ("", ""),
) -> None:
    violations.append(
        SplitViolation(
            code=code,
            dimension=dimension,
            item_a=item_a.item_id,
            item_b=item_b.item_id,
            split_a=str(item_a.split),
            split_b=str(item_b.split),
            detail=detail,
            values=values,
        )
    )


def _dimension_values(item: Item) -> list[tuple[str, str | None]]:
    grouping = item.grouping
    return [
        ("source_document_id", grouping.source_document_id),
        ("template_family_id", grouping.template_family_id),
        ("capture_device_id", grouping.capture_device_id),
        ("scene_id", grouping.scene_id),
    ]


def _check_pair(
    item_a: Item,
    item_b: Item,
    policy: SplitPolicy,
    violations: list[SplitViolation],
) -> None:
    # Only cross-split pairs matter; within-split duplicates are a separate
    # manifest-level concern.
    if item_a.split == item_b.split:
        return

    if item_a.item_id == item_b.item_id:
        _add(
            violations,
            code="split.duplicate_item_id",
            dimension="item_id",
            item_a=item_a,
            item_b=item_b,
            detail=f"item id {item_a.item_id!r} appears in two splits",
            values=(item_a.item_id, item_b.item_id),
        )

    if item_a.group_id == item_b.group_id:
        _add(
            violations,
            code="split.duplicate_group",
            dimension="group_id",
            item_a=item_a,
            item_b=item_b,
            detail=f"group id {item_a.group_id!r} appears in two splits",
            values=(item_a.group_id, item_b.group_id),
        )

    values_a = dict(_dimension_values(item_a))
    values_b = dict(_dimension_values(item_b))
    for dimension, _ in _dimension_values(item_a):
        value_a = values_a[dimension]
        value_b = values_b[dimension]
        if value_a is None or value_b is None:
            continue
        if value_a == value_b:
            _add(
                violations,
                code=f"split.shared_{dimension}",
                dimension=dimension,
                item_a=item_a,
                item_b=item_b,
                detail=(
                    f"{dimension}={value_a!r} is shared by items in "
                    f"{item_a.split} and {item_b.split}"
                ),
                values=(value_a, value_b),
            )

    files_a = {file.sha256 for file in item_a.files}
    files_b = {file.sha256 for file in item_b.files}
    shared_files = files_a & files_b
    for sha in sorted(shared_files):
        _add(
            violations,
            code="split.shared_file_sha256",
            dimension="file_sha256",
            item_a=item_a,
            item_b=item_b,
            detail=f"file sha256 {sha!r} is shared across splits",
            values=(sha, sha),
        )

    if not policy.near_duplicate_checks:
        return

    if item_a.phash64 and item_b.phash64:
        distance = hamming_distance_hex(item_a.phash64, item_b.phash64)
        if distance <= policy.phash_hamming_max:
            _add(
                violations,
                code="split.phash_near_duplicate",
                dimension="phash64",
                item_a=item_a,
                item_b=item_b,
                detail=(
                    f"pHash Hamming distance {distance} <= "
                    f"{policy.phash_hamming_max} across splits"
                ),
                values=(item_a.phash64, item_b.phash64),
            )

    if item_a.text_sample and item_b.text_sample:
        similarity = text_5gram_jaccard(
            item_a.text_sample,
            item_b.text_sample,
            size=policy.text_shingle_size,
        )
        if similarity >= policy.text_jaccard_threshold:
            _add(
                violations,
                code="split.text_near_duplicate",
                dimension="text_5gram_jaccard",
                item_a=item_a,
                item_b=item_b,
                detail=(
                    f"5-gram Jaccard similarity {similarity:.4f} >= "
                    f"{policy.text_jaccard_threshold} across splits"
                ),
                values=(f"{similarity:.6f}", f"{policy.text_jaccard_threshold}"),
            )


def check_isolation(
    manifests: Sequence[DatasetManifest],
    *,
    policy: SplitPolicy | None = None,
) -> SplitIsolationReport:
    """Check every cross-split pair for FR-03 violations."""
    active_policy = policy or SplitPolicy()
    indexed = _indexed_items(manifests)
    violations: list[SplitViolation] = []
    for left_index in range(len(indexed)):
        split_a, item_a = indexed[left_index]
        for right_index in range(left_index + 1, len(indexed)):
            split_b, item_b = indexed[right_index]
            if split_a == split_b:
                continue
            _check_pair(item_a, item_b, active_policy, violations)
    return SplitIsolationReport(
        checked_items=len(indexed),
        splits=tuple(sorted({split for split, _ in indexed})),
        violations=tuple(violations),
        policy=active_policy,
    )


def assert_no_leakage(
    manifests: Sequence[DatasetManifest],
    *,
    policy: SplitPolicy | None = None,
) -> SplitIsolationReport:
    """Raise :class:`SplitLeakageError` when any leakage is detected."""
    report = check_isolation(manifests, policy=policy)
    if not report.ok:
        raise SplitLeakageError(report)
    return report


def assign_split(
    dimensions: GroupDimensions,
    *,
    dev_fraction: float = 0.10,
    tuning_fraction: float = 0.30,
) -> SplitName:
    """Deterministically assign a group to a split by hash.

    Only used by tooling that starts from unassigned groups; frozen manifests
    always carry an explicit ``split`` value.
    """
    if not 0.0 <= dev_fraction <= 1.0:
        raise ValueError("dev_fraction must be between 0 and 1")
    if not 0.0 <= tuning_fraction <= 1.0:
        raise ValueError("tuning_fraction must be between 0 and 1")
    if dev_fraction + tuning_fraction > 1.0:
        raise ValueError("dev_fraction + tuning_fraction must not exceed 1")
    bucket = int(group_key(dimensions)[:8], 16) / 0xFFFFFFFF
    if bucket < dev_fraction:
        return SplitName.DEV_SYNTH
    if bucket < dev_fraction + tuning_fraction:
        return SplitName.TUNING_LOCAL
    return SplitName.HOLDOUT_EVAL


def iter_unique_dimension_values(
    items: Iterable[Item],
) -> dict[str, set[str]]:
    """Collect non-null dimension values, useful for diagnostics."""
    collected: dict[str, set[str]] = {
        "source_document_id": set(),
        "template_family_id": set(),
        "capture_device_id": set(),
        "scene_id": set(),
    }
    for item in items:
        for dimension, value in _dimension_values(item):
            if value is not None:
                collected[dimension].add(value)
    return collected


def is_valid_hex64(value: str) -> bool:
    """Return True when *value* is a lowercase SHA-256 digest."""
    return bool(_HEX64.match(value))


_SAFE_PATH_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def is_safe_relative_path(value: str) -> bool:
    """Return True for a traversal-free, POSIX-style relative path."""
    if value.startswith(("/", "\\")):
        return False
    if "\\" in value or ":" in value:
        return False
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return bool(_SAFE_PATH_PATTERN.match(value))
