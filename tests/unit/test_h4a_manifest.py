"""Manifest, canary and gold validation tests for the H4-A harness."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from video_scribe.privacy.benchmark_h4 import constants
from video_scribe.privacy.benchmark_h4.canaries import (
    CanaryEntry,
    CanaryLeakError,
    CanaryRegistry,
    assert_no_canary_leaks,
    load_canary_registry,
    scan_canaries,
    validate_registry,
)
from video_scribe.privacy.benchmark_h4.gold import (
    Agreement,
    Annotation,
    GoldDocument,
    Labels,
    TableCell,
    TextBlock,
    load_gold,
    normalize_unit,
    unconfirmable_ratio,
    validate_gold,
)
from video_scribe.privacy.benchmark_h4.manifest import (
    DatasetManifest,
    FileRef,
    ManifestValidationError,
    assert_valid_manifest,
    load_manifest,
    manifest_sha256,
    validate_manifest,
)
from video_scribe.privacy.benchmark_h4.splits import group_key
from video_scribe.privacy.benchmark_h4.taxonomy import (
    PolicyOutcome,
    SourceKind,
    SplitName,
)

PACKAGE_DIR = Path(constants.__file__).resolve().parent


@pytest.fixture(scope="module")
def dev_manifest() -> DatasetManifest:
    return load_manifest(constants.DEV_SYNTH_MANIFEST)


@pytest.fixture(scope="module")
def registry() -> CanaryRegistry:
    return load_canary_registry(constants.CANARY_REGISTRY_PATH)


def _codes(manifest: DatasetManifest, registry: CanaryRegistry | None = None) -> set[str]:
    return {
        violation.code
        for violation in validate_manifest(manifest, registry=registry)
    }


def _with_items(manifest: DatasetManifest, items: list) -> DatasetManifest:
    return manifest.model_copy(update={"items": items})


def test_dev_manifest_is_valid(dev_manifest: DatasetManifest, registry: CanaryRegistry) -> None:
    assert validate_manifest(dev_manifest, registry=registry) == []
    assert len(dev_manifest.items) == 10
    assert {item.leakage_control for item in dev_manifest.items} == {
        f"L{number}" for number in range(1, 11)
    }


def test_templates_are_valid(registry: CanaryRegistry) -> None:
    for path in (
        constants.TUNING_LOCAL_TEMPLATE,
        constants.HOLDOUT_EVAL_TEMPLATE,
    ):
        manifest = load_manifest(path)
        assert validate_manifest(manifest, registry=registry) == []
        assert manifest.items == []


def test_manifest_hash_is_canonical_and_sensitive(dev_manifest: DatasetManifest) -> None:
    assert manifest_sha256(dev_manifest) == manifest_sha256(dev_manifest)
    changed = dev_manifest.model_copy(update={"dataset_id": "other"})
    assert manifest_sha256(changed) != manifest_sha256(dev_manifest)


def test_group_id_matches_dimensions(dev_manifest: DatasetManifest) -> None:
    for item in dev_manifest.items:
        assert item.group_id == group_key(item.grouping.dimensions())


def test_duplicate_item_id_is_rejected(dev_manifest: DatasetManifest) -> None:
    items = [dev_manifest.items[0], dev_manifest.items[1]]
    items[1] = items[1].model_copy(update={"item_id": items[0].item_id})
    assert "items.duplicate_id" in _codes(_with_items(dev_manifest, items))


def test_group_id_mismatch_is_rejected(dev_manifest: DatasetManifest) -> None:
    item = dev_manifest.items[0].model_copy(update={"group_id": "a" * 64})
    assert "grouping.group_id_mismatch" in _codes(
        _with_items(dev_manifest, [item])
    )


def test_restricted_item_cannot_allow_cloud(dev_manifest: DatasetManifest) -> None:
    base = dev_manifest.items[0]
    source = base.source.model_copy(update={"cloud_allowed": True, "local_only": False})
    item = base.model_copy(
        update={
            "restricted": True,
            "source": source,
            "expected": base.expected.model_copy(
                update={"policy_outcome": PolicyOutcome.BLOCK}
            ),
        }
    )
    codes = _codes(_with_items(dev_manifest, [item]))
    assert "source.restricted_cloud" in codes
    assert "source.restricted_local" in codes


def test_authorized_local_requires_permission(dev_manifest: DatasetManifest) -> None:
    base = dev_manifest.items[0]
    source = base.source.model_copy(
        update={
            "kind": SourceKind.AUTHORIZED_LOCAL,
            "license": "authorized_local",
            "permission_label": None,
            "local_only": False,
        }
    )
    item = base.model_copy(update={"source": source})
    codes = _codes(_with_items(dev_manifest, [item]))
    assert "source.authorized_local_permission" in codes
    assert "source.authorized_local_flag" in codes


def test_file_path_and_mime_rules(dev_manifest: DatasetManifest) -> None:
    base = dev_manifest.items[0]
    bad_path = FileRef(path="../escape.png", sha256="0" * 64, bytes=1, mime="image/png")
    bad_mime = FileRef(path="ok.png", sha256="0" * 64, bytes=1, mime="application/x-msdownload")
    items = [
        base.model_copy(update={"files": [bad_path], "item_id": "file-path"}),
        base.model_copy(update={"files": [bad_mime], "item_id": "file-mime"}),
    ]
    codes = _codes(_with_items(dev_manifest, items))
    assert "files.unsafe_path" in codes
    assert "files.mime" in codes


def test_holdout_requires_dual_annotation(dev_manifest: DatasetManifest) -> None:
    base = dev_manifest.items[0]
    item = base.model_copy(
        update={
            "split": SplitName.HOLDOUT_EVAL,
            "synthetic": False,
            "labels": Labels(annotators=["only-one"], adjudicator=None),
        }
    )
    codes = _codes(_with_items(dev_manifest, [item]))
    assert "labels.holdout_annotators" in codes
    assert "labels.holdout_adjudicator" in codes
    assert "labels.holdout_gold" in codes


def test_holdout_with_full_annotation_passes(dev_manifest: DatasetManifest) -> None:
    base = dev_manifest.items[0]
    labels = Labels(
        gold_path="gold/item.json",
        gold_sha256="1" * 64,
        annotators=["ann-a", "ann-b"],
        adjudicator="adjudicator",
        agreement=Agreement(unit="page", kappa=0.9, bbox_iou_mean=0.9),
    )
    item = base.model_copy(
        update={
            "split": SplitName.HOLDOUT_EVAL,
            "synthetic": False,
            "labels": labels,
        }
    )
    assert validate_manifest(_with_items(dev_manifest, [item])) == []


def test_split_synthetic_rules(dev_manifest: DatasetManifest) -> None:
    base = dev_manifest.items[0]
    real_dev = base.model_copy(update={"synthetic": False, "item_id": "real-dev"})
    synthetic_holdout = base.model_copy(
        update={
            "split": SplitName.HOLDOUT_EVAL,
            "synthetic": True,
            "synthetic_control": False,
            "item_id": "synthetic-holdout",
        }
    )
    codes = _codes(_with_items(dev_manifest, [real_dev, synthetic_holdout]))
    assert "split.dev_synth_real" in codes
    assert "split.holdout_synthetic" in codes


def test_unknown_canary_is_rejected(
    dev_manifest: DatasetManifest, registry: CanaryRegistry
) -> None:
    item = dev_manifest.items[0].model_copy(
        update={"canaries": ["CANARY-H4A-NOT-REGISTERED"]}
    )
    assert "canary.unknown" in _codes(
        _with_items(dev_manifest, [item]), registry
    )


def test_under_declared_split_counts(dev_manifest: DatasetManifest) -> None:
    dev_split = dev_manifest.splits.dev_synth.model_copy(
        update={"units": 1, "groups": 1}
    )
    splits = dev_manifest.splits.model_copy(update={"dev_synth": dev_split})
    manifest = dev_manifest.model_copy(update={"splits": splits})
    codes = _codes(manifest)
    assert "splits.unit_count" in codes
    assert "splits.group_count" in codes


def test_extra_fields_are_rejected(dev_manifest: DatasetManifest) -> None:
    payload = dev_manifest.model_dump(mode="json")
    payload["unexpected"] = True
    with pytest.raises(ValidationError):
        DatasetManifest.model_validate(payload)


def test_assert_valid_manifest_raises(dev_manifest: DatasetManifest) -> None:
    payload = dev_manifest.model_dump(mode="json")
    payload["items"][0]["group_id"] = "b" * 64
    broken = DatasetManifest.model_validate(payload)
    with pytest.raises(ManifestValidationError):
        assert_valid_manifest(broken)


def test_registry_is_fictional(registry: CanaryRegistry) -> None:
    assert validate_registry(registry) == []
    assert all(
        "CANARY-H4A-" in entry.token or ".invalid" in entry.token
        for entry in registry.entries
    )


def test_registry_rejects_real_secret_patterns() -> None:
    registry = CanaryRegistry(
        entries=[
            CanaryEntry(
                canary_id="bad",
                token="sk-abcdefghijklmnopqrstuvwxyz",
                category="text",
                description="not fictional",
            )
        ]
    )
    codes = {violation.code for violation in validate_registry(registry)}
    assert "canary.not_fictional" in codes
    assert "canary.real_secret_pattern" in codes


def test_canary_scan_clean_and_leaking(registry: CanaryRegistry) -> None:
    token = registry.entries[0].token
    clean = scan_canaries({"wire": "nothing sensitive"}, registry)
    assert clean.clean
    leaking = scan_canaries({"wire": f"prefix {token} suffix"}, registry)
    assert not leaking.clean
    with pytest.raises(CanaryLeakError):
        assert_no_canary_leaks(leaking)


def test_gold_valid_and_agreement() -> None:
    gold = GoldDocument(
        item_id="gold-1",
        text_blocks=[
            TextBlock(
                id="b1",
                role="paragraph",
                bbox_norm=[0.1, 0.1, 0.9, 0.2],
                text="secret@example.invalid",
                sensitive=[
                    {
                        "class": "email",
                        "start": 0,
                        "end": 22,
                        "text": "secret@example.invalid",
                    }
                ],
            )
        ],
        table_cells=[TableCell(row=0, col=0, text="1,240.50", unit="USD")],
        annotation=Annotation(
            annotators=["a", "b"],
            adjudicator="c",
            entity_kappa=0.92,
            bbox_iou_mean=0.88,
        ),
    )
    assert validate_gold(gold) == []
    assert unconfirmable_ratio(gold) == 0.0
    assert normalize_unit(" µM. ") == "um"


def test_gold_rejects_bad_span_and_low_kappa() -> None:
    gold = GoldDocument(
        item_id="gold-2",
        text_blocks=[
            TextBlock(
                id="b1",
                role="paragraph",
                bbox_norm=[0.1, 0.1, 0.9, 0.2],
                text="short",
                sensitive=[
                    {"class": "email", "start": 0, "end": 99, "text": "other"}
                ],
            )
        ],
        annotation=Annotation(entity_kappa=0.5, bbox_iou_mean=0.5),
    )
    codes = {violation.code for violation in validate_gold(gold)}
    assert "gold.sensitive_span" in codes
    assert "gold.entity_kappa" in codes
    assert "gold.bbox_iou" in codes


def test_gold_load_roundtrip(tmp_path: Path) -> None:
    payload = {
        "item_id": "gold-3",
        "text_blocks": [
            {
                "id": "b1",
                "role": "heading",
                "bbox_norm": [0.0, 0.0, 1.0, 0.1],
                "text": "Title",
            }
        ],
        "annotation": {"annotators": ["a", "b"], "adjudicator": "c"},
    }
    path = tmp_path / "gold.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    gold = load_gold(path)
    assert gold.text_blocks[0].text == "Title"
    assert validate_gold(gold) == []


def test_benchmark_package_has_no_network_imports() -> None:
    banned = {
        "aiohttp",
        "ftplib",
        "http",
        "httpx",
        "requests",
        "smtplib",
        "socket",
        "ssl",
        "urllib",
        "urllib3",
        "websockets",
        "xmlrpc",
    }
    imported: set[str] = set()
    for path in PACKAGE_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
    assert imported & banned == set()
