"""FR-03 split isolation, smoke lane, holdout gating and CLI tests."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from video_scribe.privacy.benchmark_h4 import constants
from video_scribe.privacy.benchmark_h4.cli import main
from video_scribe.privacy.benchmark_h4.gold import Agreement, Labels
from video_scribe.privacy.benchmark_h4.manifest import (
    DatasetManifest,
    load_manifest,
)
from video_scribe.privacy.benchmark_h4.runners.holdout import (
    EvaluatorIndependenceError,
    HoldoutAccessError,
    run_holdout,
)
from video_scribe.privacy.benchmark_h4.runners.local import run_local
from video_scribe.privacy.benchmark_h4.runners.smoke import run_smoke
from video_scribe.privacy.benchmark_h4.splits import (
    SplitLeakageError,
    SplitPolicy,
    assert_no_leakage,
    check_isolation,
    group_key,
)
from video_scribe.privacy.benchmark_h4.taxonomy import SplitName


@pytest.fixture(scope="module")
def dev() -> DatasetManifest:
    return load_manifest(constants.DEV_SYNTH_MANIFEST)


def _pair(
    dev: DatasetManifest,
    *,
    a_split: SplitName = SplitName.DEV_SYNTH,
    b_split: SplitName = SplitName.TUNING_LOCAL,
) -> tuple[object, object, DatasetManifest]:
    first = dev.items[0].model_copy(update={"split": a_split})
    second = dev.items[1].model_copy(update={"split": b_split})
    manifest = dev.model_copy(update={"items": [first, second]})
    return first, second, manifest


def _cross_split(dev: DatasetManifest, **b_updates) -> object:
    first, second, manifest = _pair(dev)
    second = second.model_copy(update=b_updates)
    return check_isolation([manifest.model_copy(update={"items": [first, second]})])


def _regroup(item: object, **updates) -> object:
    grouping = item.grouping.model_copy(update=updates)
    return item.model_copy(update={"grouping": grouping})


def _flip_phash(value: str, bits: int) -> str:
    return f"{int(value, 16) ^ bits:016x}"


def _fresh_item(
    base: object, number: int, split: SplitName
) -> object:
    source_id = f"iso-doc-{number}"
    template_id = f"iso-template-{number}"
    device_id = f"iso-device-{number}"
    scene_id = f"iso-scene-{number}"
    grouping = base.grouping.model_copy(
        update={
            "source_document_id": source_id,
            "template_family_id": template_id,
            "capture_device_id": device_id,
            "scene_id": scene_id,
        }
    )
    labels = Labels(
        gold_path=f"gold/item-{number}.json",
        gold_sha256="a" * 64,
        annotators=[f"annotator-a-{number}", f"annotator-b-{number}"],
        adjudicator=f"adjudicator-{number}",
        agreement=Agreement(unit="page", kappa=0.9, bbox_iou_mean=0.9),
    )
    capture = base.capture.model_copy(
        update={
            "scene_id": scene_id,
            "device_id_hash": hashlib.sha256(device_id.encode()).hexdigest(),
        }
    )
    return base.model_copy(
        update={
            "item_id": f"iso-item-{number}",
            "group_id": group_key(grouping.dimensions()),
            "grouping": grouping,
            "capture": capture,
            "split": split,
            "synthetic": False,
            "synthetic_control": False,
            "labels": labels,
            "phash64": hashlib.sha256(f"iso-phash-{number}".encode()).hexdigest()[:16],
            "text_sample": (
                f"Fixture {number} carries isolated prose token "
                f"{hashlib.sha256(f'iso-text-{number}'.encode()).hexdigest()}"
            ),
        }
    )


def _write_manifest(manifest: DatasetManifest, path: Path) -> Path:
    path.write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2), encoding="utf-8"
    )
    return path


def test_clean_cross_split_isolation(dev: DatasetManifest) -> None:
    _, _, manifest = _pair(dev)
    report = check_isolation([manifest])
    assert report.ok
    assert report.checked_items == 2


def test_shared_source_document_is_leakage(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    second = _regroup(
        second, source_document_id=first.grouping.source_document_id
    )
    manifest = dev.model_copy(update={"items": [first, second]})
    report = check_isolation([manifest])
    dimensions = set(report.dimensions())
    assert "source_document_id" in dimensions
    assert "group_id" not in dimensions
    assert first.group_id != second.group_id


def test_shared_template_family_is_leakage(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    second = _regroup(second, template_family_id=first.grouping.template_family_id)
    report = _cross_split(dev, grouping=second.grouping)
    assert "template_family_id" in set(report.dimensions())


def test_shared_capture_device_is_leakage(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    second = _regroup(second, capture_device_id=first.grouping.capture_device_id)
    report = _cross_split(dev, grouping=second.grouping)
    assert "capture_device_id" in set(report.dimensions())


def test_shared_scene_is_leakage(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    second = _regroup(second, scene_id=first.grouping.scene_id)
    report = _cross_split(dev, grouping=second.grouping)
    assert "scene_id" in set(report.dimensions())


def test_null_device_and_scene_do_not_collide(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    second = _regroup(second, capture_device_id=None, scene_id=None)
    manifest = dev.model_copy(update={"items": [first, second]})
    report = check_isolation([manifest])
    assert report.ok


def test_phash_near_duplicate_threshold(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    near = second.model_copy(
        update={"phash64": _flip_phash(first.phash64, 0b111111)}
    )
    report = check_isolation(
        [dev.model_copy(update={"items": [first, near]})]
    )
    assert "phash64" in set(report.dimensions())

    far = second.model_copy(
        update={"phash64": _flip_phash(first.phash64, 0b1111111)}
    )
    report = check_isolation(
        [dev.model_copy(update={"items": [first, far]})]
    )
    assert "phash64" not in set(report.dimensions())


def test_text_near_duplicate_threshold(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    duplicate = second.model_copy(update={"text_sample": first.text_sample})
    report = check_isolation(
        [dev.model_copy(update={"items": [first, duplicate]})]
    )
    assert "text_5gram_jaccard" in set(report.dimensions())
    relaxed = check_isolation(
        [dev.model_copy(update={"items": [first, duplicate]})],
        policy=SplitPolicy(near_duplicate_checks=False),
    )
    assert "text_5gram_jaccard" not in set(relaxed.dimensions())


def test_shared_file_hash_is_leakage(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    shared = first.files[0] if first.files else None
    if shared is None:
        from video_scribe.privacy.benchmark_h4.manifest import FileRef

        shared = FileRef(path="shared.png", sha256="c" * 64, bytes=10, mime="image/png")
    first = first.model_copy(update={"files": [shared]})
    second = second.model_copy(update={"files": [shared]})
    report = check_isolation([dev.model_copy(update={"items": [first, second]})])
    assert "file_sha256" in set(report.dimensions())


def test_shared_item_id_is_leakage(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    second = second.model_copy(update={"item_id": first.item_id})
    report = check_isolation([dev.model_copy(update={"items": [first, second]})])
    assert "item_id" in set(report.dimensions())


def test_assert_no_leakage_raises_and_reports(dev: DatasetManifest) -> None:
    first, second, _ = _pair(dev)
    second = _regroup(
        second, source_document_id=first.grouping.source_document_id
    )
    manifest = dev.model_copy(update={"items": [first, second]})
    with pytest.raises(SplitLeakageError) as error:
        assert_no_leakage([manifest])
    assert error.value.report.violations
    assert "source_document_id" in error.value.report.dimensions()


def test_smoke_is_fast_and_reports_gates() -> None:
    started = time.perf_counter()
    payload = run_smoke()
    elapsed = time.perf_counter() - started
    assert elapsed < 5.0
    assert payload["status"] == "ok"
    assert payload["failures"] == []
    assert payload["hard_gates"]["G2"]["status"] == "PASS"
    assert payload["hard_gates"]["G3"]["status"] == "PASS"
    assert payload["hard_gates"]["G1"]["status"] == "BLOCKED"
    assert payload["gate_counts"]["FAIL"] == 0
    assert payload["detection_summary"]["canary_leak_count"] == 0
    assert payload["detection_summary"]["residual_leak_rate"] == 0.0
    assert payload["self_tests"]["split_isolation"] is True
    assert payload["self_tests"]["canary_scanner"] is True
    assert payload["h7_passed"] is True
    assert len(payload["h7"]) == 4
    assert payload["fidelity"]["status"] == "PASS"
    json.dumps(payload)


def test_smoke_never_reads_local_or_holdout(monkeypatch: pytest.MonkeyPatch) -> None:
    original_open = Path.open

    def guarded(self: Path, *args, **kwargs):
        normalized = str(self).lower().replace("\\", "/")
        if "/benchmarks/h4a/local/" in normalized or "/benchmarks/h4a/holdout/" in (
            normalized
        ):
            raise AssertionError(f"smoke lane attempted to read {self}")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    assert run_smoke()["status"] == "ok"


def test_cli_smoke_and_validation(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert main(["smoke", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"

    assert main(["validate-manifest", str(constants.DEV_SYNTH_MANIFEST), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "ok"

    dev = load_manifest(constants.DEV_SYNTH_MANIFEST)
    broken = dev.model_dump(mode="json")
    broken["items"][1]["item_id"] = broken["items"][0]["item_id"]
    broken_path = tmp_path / "broken.json"
    broken_path.write_text(json.dumps(broken), encoding="utf-8")
    assert main(["validate-manifest", str(broken_path), "--json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "invalid"

    assert (
        main(
            [
                "check-splits",
                str(constants.DEV_SYNTH_MANIFEST),
                str(constants.TUNING_LOCAL_TEMPLATE),
                str(constants.HOLDOUT_EVAL_TEMPLATE),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_cli_holdout_requires_attestation(
    capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["holdout", "--manifest", str(constants.HOLDOUT_EVAL_TEMPLATE)]) == 2
    assert "allow-holdout" in capsys.readouterr().err
    with pytest.raises(SystemExit) as error:
        main(["holdout", "--help"])
    assert error.value.code == 0


def test_holdout_refusal_matrix(dev: DatasetManifest, tmp_path: Path) -> None:
    holdout_manifest = dev.model_copy(
        update={"items": [_fresh_item(dev.items[0], 100, SplitName.HOLDOUT_EVAL)]}
    )
    holdout_path = _write_manifest(holdout_manifest, tmp_path / "holdout.json")
    attestation = {
        "evaluator_id": "evaluator-1",
        "implemented_subsystems": ["detector"],
        "evaluated_subsystems": ["exporter"],
    }
    with pytest.raises(HoldoutAccessError):
        run_holdout(holdout_path)
    with pytest.raises(HoldoutAccessError):
        run_holdout(holdout_path, allow_holdout=True)
    with pytest.raises(EvaluatorIndependenceError):
        run_holdout(
            holdout_path,
            allow_holdout=True,
            attestation={
                "evaluator_id": "evaluator-1",
                "implemented_subsystems": ["detector"],
                "evaluated_subsystems": ["detector"],
            },
        )
    with pytest.raises(HoldoutAccessError):
        run_holdout(holdout_path, allow_holdout=True, attestation=attestation)
    # P2-2: single-split isolation (dev_synth only, omitting tuning_local) must fail
    with pytest.raises(HoldoutAccessError, match="tuning_local"):
        run_holdout(
            holdout_path,
            allow_holdout=True,
            attestation=attestation,
            isolation_manifests=[dev],
        )
    # P2-2: whitespace-only evaluator_id or subsystem entries must fail
    with pytest.raises(HoldoutAccessError):
        run_holdout(
            holdout_path,
            allow_holdout=True,
            attestation={
                "evaluator_id": "   ",
                "implemented_subsystems": ["detector"],
                "evaluated_subsystems": ["exporter"],
            },
            isolation_manifests=[dev],
        )
    with pytest.raises(HoldoutAccessError):
        run_holdout(
            holdout_path,
            allow_holdout=True,
            attestation={
                "evaluator_id": "evaluator-1",
                "implemented_subsystems": ["   "],
                "evaluated_subsystems": ["exporter"],
            },
            isolation_manifests=[dev],
        )


def test_holdout_runs_with_disjoint_attestation(
    dev: DatasetManifest, tmp_path: Path
) -> None:
    holdout_manifest = dev.model_copy(
        update={"items": [_fresh_item(dev.items[0], 100, SplitName.HOLDOUT_EVAL)]}
    )
    tuning_manifest = dev.model_copy(
        update={"items": [_fresh_item(dev.items[0], 200, SplitName.TUNING_LOCAL)]}
    )
    holdout_path = _write_manifest(holdout_manifest, tmp_path / "holdout.json")
    marker = tmp_path / "holdout-consumed.json"
    attestation = {
        "evaluator_id": "evaluator-1",
        "implemented_subsystems": ["detector"],
        "evaluated_subsystems": ["exporter"],
    }
    report = run_holdout(
        holdout_path,
        allow_holdout=True,
        attestation=attestation,
        isolation_manifests=[dev, tuning_manifest],
        consumed_marker=marker,
    )
    assert report.status == "ok"
    assert report.item_count == 1
    assert marker.exists()
    with pytest.raises(HoldoutAccessError):
        run_holdout(
            holdout_path,
            allow_holdout=True,
            attestation=attestation,
            isolation_manifests=[dev, tuning_manifest],
            consumed_marker=marker,
        )


def test_local_runner_respects_holdout_opt_in(
    dev: DatasetManifest, tmp_path: Path
) -> None:
    tuning_manifest = dev.model_copy(
        update={"items": [_fresh_item(dev.items[0], 200, SplitName.TUNING_LOCAL)]}
    )
    tuning_path = _write_manifest(tuning_manifest, tmp_path / "tuning.json")
    assert run_local(tuning_path)["status"] == "ok"

    holdout_manifest = dev.model_copy(
        update={"items": [_fresh_item(dev.items[0], 100, SplitName.HOLDOUT_EVAL)]}
    )
    holdout_path = _write_manifest(holdout_manifest, tmp_path / "holdout.json")
    with pytest.raises(HoldoutAccessError):
        run_local(holdout_path)
    assert run_local(holdout_path, allow_holdout=True)["status"] == "ok"
