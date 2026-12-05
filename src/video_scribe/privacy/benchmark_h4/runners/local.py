"""Local tuning-split runner for private, non-sealed benchmark data."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..manifest import load_manifest, manifest_sha256, validate_manifest
from ..splits import check_isolation
from ..taxonomy import SourceKind, SplitName
from .holdout import HoldoutAccessError


def run_local(
    manifest_path: Path | str,
    *,
    allow_holdout: bool = False,
    allow_local_only: bool = False,
    extra_manifests: Sequence[Path | str] = (),
) -> dict[str, Any]:
    """Validate a local tuning manifest and its cross-split isolation."""
    manifest = load_manifest(manifest_path)
    holdout_items = [
        item for item in manifest.items if item.split is SplitName.HOLDOUT_EVAL
    ]
    if holdout_items and not allow_holdout:
        raise HoldoutAccessError(
            "holdout items present; pass allow_holdout=True to proceed"
        )
    local_only_items = [
        item
        for item in manifest.items
        if item.restricted
        or item.source.local_only
        or item.source.kind is SourceKind.AUTHORIZED_LOCAL
    ]
    if local_only_items and not allow_local_only:
        raise HoldoutAccessError(
            "restricted or local-only items present; pass allow_local_only=True"
        )

    violations = validate_manifest(manifest)
    if violations:
        return {
            "status": "invalid",
            "dataset_id": manifest.dataset_id,
            "manifest_sha256": manifest_sha256(manifest),
            "failure_count": len(violations),
            "failures": [violation.to_dict() for violation in violations],
        }

    extra = [load_manifest(path) for path in extra_manifests]
    isolation = check_isolation([manifest, *extra])
    return {
        "status": "ok",
        "dataset_id": manifest.dataset_id,
        "manifest_sha256": manifest_sha256(manifest),
        "item_count": len(manifest.items),
        "split_counts": {
            str(split): sum(1 for item in manifest.items if item.split is split)
            for split in SplitName
        },
        "isolation": isolation.to_dict(),
    }
