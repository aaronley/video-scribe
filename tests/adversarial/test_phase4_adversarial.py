# ruff: noqa: E501
"""Phase 4 adversarial tests: revision pipeline, CLI matrix, and report import UI."""

from __future__ import annotations

import html as html_mod
import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.export.report import build_report_payload
from video_scribe.pipeline import PipelineError, VideoScribePipeline
from video_scribe.revision import (
    REVISION_HISTORY_SCHEMA,
    BlockPatch,
    RevisionCache,
    RevisionError,
    RevisionHistory,
    RevisionHistoryEntry,
    RevisionRecord,
    cache_key,
    save_revision_history,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    FigureType,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    VideoMeta,
)
from video_scribe.state.store import JobStore

JOB_ID = "job_phase4"
XSS_REASON = 'repaired <img src=x onerror="window.__xss=1"> text'
_DATA_RE = re.compile(
    r'<script[^>]*id="vs-report-data"[^>]*>(.*?)</script>', re.DOTALL
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write_png(path: Path, size: tuple[int, int] = (120, 80), color: tuple[int, int, int] = (30, 60, 90)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)


def _keyframe(work: Path, index: int) -> KeyframeRecord:
    path = work / "keyframes" / f"kf_{index:05d}.png"
    _write_png(path, color=(index * 30, 40, 50))
    return KeyframeRecord(
        frame_id=f"kf_{index:05d}",
        seq_index=index,
        timestamp_sec=float(index),
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(path),
        width=120,
        height=80,
    )


def _make_job(
    tmp_path: Path,
    *,
    stage: StageName = StageName.DONE,
    job_id: str = JOB_ID,
    history: bool = True,
) -> tuple[Path, Path, MergedDocument]:
    work_root = tmp_path / "work"
    work = work_root / job_id
    store = JobStore(work)
    frames = [_keyframe(work, 1), _keyframe(work, 2)]
    store.upsert_keyframes(frames)
    _write_png(work / "assets" / "fig_001.png", (40, 20), (200, 20, 20))
    document = MergedDocument(
        job_id=job_id,
        title="Original title",
        source_video=str(tmp_path / "video.mp4"),
        detected_mode=MotionMode.SCROLL,
        total_keyframes=len(frames),
        total_batches=2,
        blocks=[
            DocumentBlock(block_id="b1", block_type=BlockType.HEADING, text="Original title", heading_level=1),
            DocumentBlock(
                block_id="b2",
                block_type=BlockType.PARAGRAPH,
                text="Body text from the recording",
                provenance=ProvenanceRef(
                    frame_ids=["kf_00001"], timestamp_start=1.0, timestamp_end=2.0, batch_id="batch_0001"
                ),
            ),
            DocumentBlock(
                block_id="b3",
                block_type=BlockType.FIGURE,
                figure_type=FigureType.DIAGRAM,
                figure_asset_path="assets/fig_001.png",
                provenance=ProvenanceRef(
                    frame_ids=["kf_00002"], timestamp_start=2.0, timestamp_end=3.0, batch_id="batch_0002"
                ),
            ),
        ],
    )
    manifest = JobManifest(
        job_id=job_id,
        video_meta=VideoMeta(
            path=str(tmp_path / "video.mp4"),
            duration_sec=12.0,
            width=120,
            height=80,
            fps=30.0,
            avg_fps=30.0,
        ),
        requested_mode=MotionMode.SCROLL,
        detected_mode=MotionMode.SCROLL,
        current_stage=stage,
        status=JobStatus.COMPLETED,
        total_keyframes=len(frames),
        total_batches=2,
        created_at=_now(),
        updated_at=_now(),
    )
    store.save_manifest(manifest)
    store.save_merged_document(document)
    if history:
        _apply_default_revision(work_root, work)
    return work_root, work, document


def _apply_default_revision(work_root: Path, work: Path) -> None:
    patch = {
        "schema": "video-scribe-revision-patch/1.0",
        "job_id": JOB_ID,
        "edits": [
            {"block_id": "b1", "fields": {"text": "Revised title"}, "reason": XSS_REASON},
            {"block_id": "b2", "fields": {"text": "Body text, revised"}, "reason": "typo"},
            {
                "block_id": "b3",
                "fields": {"figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.7, "y2": 0.9}},
                "reason": "crop",
            },
        ],
    }
    patch_path = work.parent / "apply_patch.json"
    patch_path.write_text(json.dumps(patch), encoding="utf-8")
    pipeline = VideoScribePipeline(work_root=work_root)
    pipeline.apply_revision_patch(
        patch_path,
        JOB_ID,
        work_dir=work,
        run_export=False,
        generate_report=False,
    )


def _review(*items: dict[str, object], actionable: tuple[dict[str, object], ...] = ()) -> dict[str, object]:
    return {
        "schema": "video-scribe-review/1.1",
        "job_id": JOB_ID,
        "items": list(items),
        "actionable_items": list(actionable),
    }


def _write_review(tmp_path: Path, payload: dict[str, object]) -> Path:
    path = tmp_path / "review.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _report_payload(report_path: Path) -> dict[str, object]:
    match = _DATA_RE.search(report_path.read_text(encoding="utf-8"))
    assert match is not None, "report payload hook missing"
    return json.loads(html_mod.unescape(match.group(1)))


def _fast_export() -> ExportOptions:
    return ExportOptions(formats=[ExportFormat.MARKDOWN], prefer_pandoc=False)


# ------------------------------------------------------------------ path safety
def test_plan_revision_never_creates_stray_job_dirs(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    pipeline = VideoScribePipeline(work_root=work_root)
    review = _write_review(tmp_path, _review({"block_id": "b1", "status": "flagged"}))

    with pytest.raises(PipelineError, match="Unsafe job id|escapes"):
        pipeline.plan_revision(review, "..", work_dir=None)
    with pytest.raises(PipelineError, match="Unsafe job id|escapes"):
        pipeline.plan_revision(review, "../outside", work_dir=None)
    with pytest.raises(PipelineError, match="does not exist"):
        pipeline.plan_revision(review, "missing_job", work_dir=None)
    assert not (work_root / "missing_job").exists()
    assert not (work_root / ".." / "outside").exists()

    traversal = _write_review(tmp_path, {**_review(), "job_id": "../escaped"})
    with pytest.raises(PipelineError):
        pipeline.plan_revision(traversal, None, work_dir=None)
    assert not (work_root.parent / "escaped").exists()
    assert work.is_dir()


def test_revision_requires_existing_job_and_revisable_stage(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    plain = tmp_path / "plain"
    plain.mkdir()
    pipeline = VideoScribePipeline(work_root=work_root)
    review = _write_review(tmp_path, _review({"block_id": "b1", "status": "flagged"}))
    with pytest.raises(PipelineError, match="state.db"):
        pipeline.plan_revision(review, None, work_dir=plain)
    assert not (plain / "state.db").exists()
    assert not (plain / "keyframes").exists()

    stage_root, stage_work, _ = _make_job(tmp_path / "staged", stage=StageName.SCAN, history=False)
    pipeline = VideoScribePipeline(work_root=stage_root)
    with pytest.raises(PipelineError, match="stage"):
        pipeline.plan_revision(review, JOB_ID, work_dir=stage_work)


# ------------------------------------------------------------------- plan/apply
def test_plan_only_empty_actionable_is_clean(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    pipeline = VideoScribePipeline(work_root=work_root)
    review = _write_review(tmp_path, _review({"block_id": "b1", "status": "verified"}))
    plan = pipeline.plan_revision(review, JOB_ID, work_dir=work)
    assert plan.targets == []
    assert plan.summary.total_actionable == 0
    assert (work / "revision_plan.json").is_file()


def test_apply_cascades_export_report_and_history(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    pipeline = VideoScribePipeline(work_root=work_root)
    patch = {
        "schema": "video-scribe-revision-patch/1.0",
        "job_id": JOB_ID,
        "edits": [
            {"block_id": "b2", "fields": {"text": "Clean paragraph"}, "reason": "typo"},
            {
                "block_id": "b3",
                "fields": {"figure_bbox": {"x1": 0.2, "y1": 0.2, "x2": 0.8, "y2": 0.8}},
                "reason": "crop",
            },
        ],
    }
    patch_path = tmp_path / "patch.json"
    patch_path.write_text(json.dumps(patch), encoding="utf-8")
    output = tmp_path / "output"
    result = pipeline.apply_revision_patch(
        patch_path,
        JOB_ID,
        work_dir=work,
        output_dir=output,
        export_options=_fast_export(),
    )
    assert result.source == "patch"
    assert result.revision_id == "rev_0001"
    assert result.applied_block_ids == ["b2", "b3"]
    assert result.recropped_block_ids == ["b3"]
    assert result.export_result is not None
    assert result.report_artifact is not None
    assert result.report_artifact.path.is_file()
    assert (output / "inspection_report.html").is_file()
    history = json.loads((work / "revision_history.json").read_text(encoding="utf-8"))
    assert history["schema"] == "video-scribe-revision-history/1.0"
    assert history["revisions"][0]["entries"][0]["changed_fields"] == ["text"]

    payload = _report_payload(result.report_artifact.path)
    assert payload["stats"]["revised_count"] == 2
    assert len(payload["revisions"]) == 1
    revisions = {block["block_id"]: block["revision"] for block in payload["blocks"]}
    assert revisions["b2"]["reason"] == "typo"
    assert revisions["b1"] is None
    assert revisions["b3"]["changed_fields"] == ["figure_bbox"]
    html_text = result.report_artifact.path.read_text(encoding="utf-8")
    assert "rev-banner" in html_text
    assert "<img src=x onerror" not in html_text


def test_report_backward_compatible_without_history(tmp_path: Path) -> None:
    _, _, document = _make_job(tmp_path, history=False)
    payload = build_report_payload(document)
    assert payload["schema_version"] == "1.0"
    assert payload["stats"]["revised_count"] == 0
    assert payload["revisions"] == []
    assert all(block["revision"] is None for block in payload["blocks"])


def test_generate_report_tolerates_corrupt_history(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    (work / "revision_history.json").write_text("{broken", encoding="utf-8")
    pipeline = VideoScribePipeline(work_root=work_root)
    artifact = pipeline.generate_report(JOB_ID, work_dir=work)
    assert artifact.path.is_file()
    assert any("revision history" in warning for warning in artifact.warnings)
    payload = _report_payload(artifact.path)
    assert payload["stats"]["revised_count"] == 0


def test_corrupt_history_fails_before_any_partial_write(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    document_before = (work / "merged_document.json").read_bytes()
    asset_before = (work / "assets" / "fig_001.png").read_bytes()
    corrupt = "{broken"
    history_path = work / "revision_history.json"
    history_path.write_text(corrupt, encoding="utf-8")
    patch = {
        "schema": "video-scribe-revision-patch/1.0",
        "job_id": JOB_ID,
        "edits": [
            {"block_id": "b2", "fields": {"text": "Should not persist"}},
            {
                "block_id": "b3",
                "fields": {"figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.6, "y2": 0.6}},
            },
        ],
    }
    patch_path = tmp_path / "patch.json"
    patch_path.write_text(json.dumps(patch), encoding="utf-8")
    pipeline = VideoScribePipeline(work_root=work_root)
    with pytest.raises(RevisionError, match="Malformed"):
        pipeline.apply_revision_patch(
            patch_path, JOB_ID, work_dir=work, run_export=False, generate_report=False
        )
    assert (work / "merged_document.json").read_bytes() == document_before
    assert (work / "assets" / "fig_001.png").read_bytes() == asset_before
    assert sorted(path.name for path in (work / "assets").iterdir()) == ["fig_001.png"]
    assert history_path.read_text(encoding="utf-8") == corrupt
    document = JobStore(work).load_merged_document()
    assert document is not None
    assert {block.block_id: block.text for block in document.blocks}["b2"] == (
        "Body text from the recording"
    )


def test_foreign_history_job_id_fails_before_any_write(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    document_before = (work / "merged_document.json").read_bytes()
    asset_before = (work / "assets" / "fig_001.png").read_bytes()
    foreign = {
        "schema": REVISION_HISTORY_SCHEMA,
        "job_id": "job_other",
        "revisions": [],
    }
    history_path = work / "revision_history.json"
    history_text = json.dumps(foreign)
    history_path.write_text(history_text, encoding="utf-8")
    patch = {
        "schema": "video-scribe-revision-patch/1.0",
        "job_id": JOB_ID,
        "edits": [
            {"block_id": "b2", "fields": {"text": "Should not persist"}},
            {
                "block_id": "b3",
                "fields": {"figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.6, "y2": 0.6}},
            },
        ],
    }
    patch_path = tmp_path / "patch.json"
    patch_path.write_text(json.dumps(patch), encoding="utf-8")
    pipeline = VideoScribePipeline(work_root=work_root)
    with pytest.raises(RevisionError, match="belongs to job"):
        pipeline.apply_revision_patch(
            patch_path, JOB_ID, work_dir=work, run_export=False, generate_report=False
        )
    assert (work / "merged_document.json").read_bytes() == document_before
    assert (work / "assets" / "fig_001.png").read_bytes() == asset_before
    assert sorted(path.name for path in (work / "assets").iterdir()) == ["fig_001.png"]
    assert history_path.read_text(encoding="utf-8") == history_text


def test_applied_revision_records_field_snapshots(tmp_path: Path) -> None:
    _, work, _ = _make_job(tmp_path)
    history = json.loads((work / "revision_history.json").read_text(encoding="utf-8"))
    entries = {entry["block_id"]: entry for entry in history["revisions"][0]["entries"]}
    assert entries["b2"]["before"] == {"text": "Body text from the recording"}
    assert entries["b2"]["after"] == {"text": "Body text, revised"}
    assert entries["b3"]["before"] == {"figure_bbox": None}
    assert entries["b3"]["after"] == {"figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.7, "y2": 0.9}}

    payload = _report_payload(
        VideoScribePipeline(work_root=tmp_path / "work").generate_report(JOB_ID, work_dir=work).path
    )
    revisions = {block["block_id"]: block["revision"] for block in payload["blocks"]}
    assert revisions["b2"]["before"] == {"text": "Body text from the recording"}
    assert revisions["b2"]["after"] == {"text": "Body text, revised"}
    assert revisions["b2"]["history_count"] == 1
    assert revisions["b2"]["source"] == "patch"
    assert payload["revisions"][0]["entries"][1]["before"] == {"text": "Body text from the recording"}


def test_report_renders_legacy_history_without_snapshots(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    legacy = {
        "schema": REVISION_HISTORY_SCHEMA,
        "job_id": JOB_ID,
        "revisions": [
            {
                "revision_id": "rev_0001",
                "applied_at": "2026-01-01T00:00:00+00:00",
                "source": "patch",
                "review_path": None,
                "entries": [
                    {
                        "block_id": "b2",
                        "action": "update",
                        "changed_fields": ["text"],
                        "reason": "legacy",
                    }
                ],
            }
        ],
    }
    (work / "revision_history.json").write_text(json.dumps(legacy), encoding="utf-8")
    artifact = VideoScribePipeline(work_root=work_root).generate_report(JOB_ID, work_dir=work)
    assert artifact.path.is_file()
    assert not any("revision history" in warning for warning in artifact.warnings)
    payload = _report_payload(artifact.path)
    revisions = {block["block_id"]: block["revision"] for block in payload["blocks"]}
    assert revisions["b2"]["before"] == {}
    assert revisions["b2"]["after"] == {}
    assert revisions["b2"]["history_count"] == 1
    assert revisions["b2"]["source"] == "patch"
    assert payload["revisions"][0]["entries"][0]["before"] == {}


def test_apply_infers_job_from_review_and_refuses_foreign_assets(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    store = JobStore(work)
    document = store.load_merged_document()
    assert document is not None
    blocks = [
        block.model_copy(update={"figure_asset_path": "legacy/fig_001.png"})
        if block.block_id == "b3"
        else block
        for block in document.blocks
    ]
    store.save_merged_document(document.model_copy(update={"blocks": blocks}))
    review = _write_review(tmp_path, _review({"block_id": "b2", "status": "flagged"}))
    patch = {
        "schema": "video-scribe-revision-patch/1.0",
        "edits": [
            {"block_id": "b2", "fields": {"text": "Inferred job"}},
            {
                "block_id": "b3",
                "fields": {"figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.6, "y2": 0.6}},
            },
        ],
    }
    patch_path = tmp_path / "no_job_patch.json"
    patch_path.write_text(json.dumps(patch), encoding="utf-8")
    pipeline = VideoScribePipeline(work_root=work_root)
    result = pipeline.apply_revision_patch(
        patch_path, review_path=review, run_export=False, generate_report=False
    )
    assert result.job_id == JOB_ID
    updated = {block.block_id: block for block in result.document.blocks}
    assert updated["b3"].figure_asset_path == "assets/fig_002.png"
    assert (work / "assets" / "fig_002.png").is_file()


# ------------------------------------------------------------------- VLM path
class FakeReviser:
    model_name = "fake-reviser"

    def __init__(self, *, fail_after: int | None = None) -> None:
        self.calls: list[str] = []
        self.fail_after = fail_after

    def __call__(self, request: object) -> dict[str, object]:
        block_id = request.block_id
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise RuntimeError("simulated interruption")
        self.calls.append(block_id)
        return {
            "block_id": block_id,
            "fields": {"text": f"VLM revised {block_id}"},
            "reason": "vlm pass",
        }


def test_vlm_empty_actionable_is_noop(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    pipeline = VideoScribePipeline(work_root=work_root)
    review = _write_review(tmp_path, _review({"block_id": "b1", "status": "verified"}))
    reviser = FakeReviser()
    result = pipeline.revise_with_vlm(
        review, JOB_ID, work_dir=work, reviser=reviser, run_export=False, generate_report=False
    )
    assert result.source == "noop"
    assert result.revision_id is None
    assert result.history_path is None
    assert reviser.calls == []
    assert not (work / "revision_history.json").exists()


def test_vlm_unknown_block_fails_before_any_call(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    pipeline = VideoScribePipeline(work_root=work_root)
    review = _write_review(tmp_path, _review({"block_id": "ghost", "status": "flagged"}))
    reviser = FakeReviser()
    with pytest.raises(RevisionError, match="unknown block ids"):
        pipeline.revise_with_vlm(
            review, JOB_ID, work_dir=work, reviser=reviser, run_export=False, generate_report=False
        )
    assert reviser.calls == []
    assert not (work / "revision_cache.json").exists()


def test_vlm_revision_and_cache_resume(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    pipeline = VideoScribePipeline(work_root=work_root)
    review = _write_review(
        tmp_path,
        _review(
            {"block_id": "b2", "status": "flagged", "note": "fix"},
            {"block_id": "b3", "status": "flagged", "note": "crop"},
        ),
    )
    interrupted = FakeReviser(fail_after=1)
    with pytest.raises(RuntimeError, match="simulated"):
        pipeline.revise_with_vlm(
            review,
            JOB_ID,
            work_dir=work,
            reviser=interrupted,
            run_export=False,
            generate_report=False,
        )
    assert interrupted.calls == ["b2"]
    assert (work / "revision_cache.json").is_file()
    cached_payload = json.loads((work / "revision_cache.json").read_text(encoding="utf-8"))
    assert len(cached_payload["entries"]) == 1

    resumed = FakeReviser()
    result = pipeline.revise_with_vlm(
        review,
        JOB_ID,
        work_dir=work,
        reviser=resumed,
        run_export=False,
        generate_report=False,
    )
    assert resumed.calls == ["b3"]
    assert result.cached_block_ids == ["b2"]
    assert result.source == "vlm"
    assert result.applied_block_ids == ["b2", "b3"]
    history = json.loads((work / "revision_history.json").read_text(encoding="utf-8"))
    assert history["revisions"][0]["source"] == "vlm"


def test_vlm_invalid_payload_never_persists_cache(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    pipeline = VideoScribePipeline(work_root=work_root)
    review = _write_review(tmp_path, _review({"block_id": "b2", "status": "flagged"}))

    def bad_reviser(request: object) -> dict[str, object]:
        return {"block_id": "b2", "fields": {"block_id": "nope"}}

    with pytest.raises(Exception, match="Invalid|block_id"):
        pipeline.revise_with_vlm(
            review, JOB_ID, work_dir=work, reviser=bad_reviser, run_export=False, generate_report=False
        )
    assert not (work / "revision_cache.json").exists()


def test_vlm_cache_hit_with_mismatched_block_is_rejected(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    pipeline = VideoScribePipeline(work_root=work_root)
    review = _write_review(
        tmp_path, _review({"block_id": "b2", "status": "flagged", "note": "fix"})
    )
    plan = pipeline.plan_revision(review, JOB_ID, work_dir=work)
    target = plan.targets[0]
    key = cache_key(
        job_id=JOB_ID,
        block_id=target.block_id,
        status=target.status,
        review_note=target.note,
        model_name=FakeReviser.model_name,
        current_block=target.current_block,
        frame_ids=target.frame_ids,
    )
    cache = RevisionCache(work, job_id=JOB_ID)
    cache.put(key, BlockPatch(block_id="b1", fields={"text": "tampered"}))
    reviser = FakeReviser()
    with pytest.raises(RevisionError, match="cache entry"):
        pipeline.revise_with_vlm(
            review,
            JOB_ID,
            work_dir=work,
            reviser=reviser,
            run_export=False,
            generate_report=False,
        )
    assert reviser.calls == []
    assert not (work / "revision_history.json").exists()


# ------------------------------------------------------------------------ CLI
def _invoke(*args: str):
    return CliRunner().invoke(app, list(args))


def test_cli_conflict_matrix_exits_two(tmp_path: Path) -> None:
    review = _write_review(tmp_path, _review({"block_id": "b1", "status": "flagged"}))
    patch = tmp_path / "patch.json"
    patch.write_text("{}", encoding="utf-8")
    cases = [
        ("revise",),
        ("revise", "--plan-only", "--vlm", "-r", str(review)),
        ("revise", "--plan-only", "-r", str(review), "--plan-out", str(tmp_path / "p.json"), "--no-export"),
        ("revise", "--plan-only"),
        ("revise", "--vlm"),
        ("revise", "--apply-patch", str(patch), "--plan-out", str(tmp_path / "p.json")),
        ("revise", "--plan-only", "-r", str(review), "--lang", "fr"),
        ("revise", "--apply-patch", str(patch), "--format", "epub"),
        ("revise", "--apply-patch", str(patch), "--diagram-mode", "spin"),
    ]
    for args in cases:
        result = _invoke(*args)
        assert result.exit_code == 2, (args, result.output)


def test_cli_plan_only_json_is_pure_stdout(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    review = _write_review(tmp_path, _review({"block_id": "b2", "status": "flagged", "note": "fix"}))
    result = _invoke(
        "revise",
        "--plan-only",
        "-r",
        str(review),
        "--work-dir",
        str(work),
        "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["schema"] == "video-scribe-revision-plan/1.0"
    assert payload["job_id"] == JOB_ID
    assert payload["summary"]["matched_blocks"] == 1
    assert "\x1b[" not in result.stdout
    assert (work / "revision_plan.json").is_file()


def test_cli_plan_only_empty_actionable_succeeds(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    review = _write_review(tmp_path, _review({"block_id": "b1", "status": "verified"}))
    result = _invoke("revise", "--plan-only", "-r", str(review), "--work-dir", str(work), "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["targets"] == []


def test_cli_apply_json_summary(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    patch = {
        "schema": "video-scribe-revision-patch/1.0",
        "job_id": JOB_ID,
        "edits": [{"block_id": "b2", "fields": {"text": "CLI revised"}}],
    }
    patch_path = tmp_path / "patch.json"
    patch_path.write_text(json.dumps(patch), encoding="utf-8")
    result = _invoke(
        "revise",
        "--apply-patch",
        str(patch_path),
        "--work-dir",
        str(work),
        "--no-export",
        "--no-report",
        "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {
        "job_id",
        "revision_id",
        "source",
        "applied_block_ids",
        "deleted_block_ids",
        "recropped_block_ids",
        "cached_block_ids",
        "warnings",
        "export_artifacts",
        "report_path",
    }
    assert payload["revision_id"] == "rev_0001"
    assert payload["applied_block_ids"] == ["b2"]


def test_cli_review_job_mismatch_fails_cleanly(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    review = _write_review(tmp_path, {**_review(), "job_id": "other_job"})
    result = _invoke("revise", "--plan-only", "-r", str(review), "--work-dir", str(work))
    assert result.exit_code == 1
    assert "does not match" in result.output


def test_cli_config_error_stays_off_json_stdout(tmp_path: Path) -> None:
    review = _write_review(tmp_path, _review({"block_id": "b1", "status": "flagged"}))
    result = _invoke(
        "revise",
        "--plan-only",
        "-r",
        str(review),
        "--config",
        str(tmp_path / "missing.toml"),
        "--json",
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Config error" in result.stderr


# --------------------------------------------------------------- headless HTML
_HEADLESS_BROWSERS = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path("/usr/bin/chromium"),
    Path("/usr/bin/chromium-browser"),
    Path("/usr/bin/google-chrome"),
)


def _headless_browser() -> Path | None:
    for candidate in _HEADLESS_BROWSERS:
        if candidate.is_file():
            return candidate
    return None


def _run_headless(page_html: Path, script: str, tmp_path: Path) -> list[dict[str, object]]:
    browser = _headless_browser()
    assert browser is not None
    text = page_html.read_text(encoding="utf-8")
    assert "</body>" in text
    harness = page_html.with_name("harness.html")
    harness.write_text(text.replace("</body>", f"<script>{script}</script></body>", 1), encoding="utf-8")
    completed = subprocess.run(
        [
            str(browser),
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-extensions",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1440,900",
            f"--user-data-dir={tmp_path / 'profile'}",
            "--virtual-time-budget=5000",
            "--dump-dom",
            harness.resolve().as_uri(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    match = re.search(r'<pre id="vs-results">(.*?)</pre>', completed.stdout, re.DOTALL)
    assert match is not None, completed.stdout[-2000:]
    return json.loads(html_mod.unescape(match.group(1)))


def _build_report(tmp_path: Path) -> Path:
    work_root, work, _ = _make_job(tmp_path)
    pipeline = VideoScribePipeline(work_root=work_root)
    artifact = pipeline.generate_report(JOB_ID, work_dir=work)
    return artifact.path


def _build_revision_diff_report(tmp_path: Path) -> Path:
    work_root, work, _ = _make_job(tmp_path, history=False)
    short_before = "# Guide\nkeep alpha\nkeep beta\nold line\ntail shared"
    short_after = "# Guide\nkeep alpha\nkeep beta\nnew line\ntail shared"
    long_before = "\n".join(f"before line {i}" for i in range(300))
    long_after = "\n".join(
        [f"after line {i}" for i in range(298)]
        + ['<script>alert(1)</script>', '<img src=x onerror="window.__xss=2">']
    )
    hostile_reason = 'repaired <img src=x onerror="window.__xss=3"> text'
    history = RevisionHistory(
        schema=REVISION_HISTORY_SCHEMA,
        job_id=JOB_ID,
        revisions=[
            RevisionRecord(
                revision_id="rev_0001",
                applied_at="2026-02-01T10:00:00+00:00",
                source="patch",
                entries=[
                    RevisionHistoryEntry(
                        block_id="b1",
                        action="update",
                        changed_fields=["text"],
                        reason="merge fix",
                        before={"text": short_before},
                        after={"text": short_after},
                    ),
                    RevisionHistoryEntry(
                        block_id="b2",
                        action="update",
                        changed_fields=["text"],
                        reason=hostile_reason,
                        before={"text": "Body text from the recording"},
                        after={"text": "Body text, revised"},
                    ),
                    RevisionHistoryEntry(
                        block_id="b3",
                        action="update",
                        changed_fields=["figure_bbox"],
                        reason="crop",
                        before={"figure_bbox": {"x1": 0.2, "y1": 0.2, "x2": 0.8, "y2": 0.8}},
                        after={"figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.7, "y2": 0.9}},
                    ),
                ],
            ),
            RevisionRecord(
                revision_id="rev_0002",
                applied_at="2026-02-02T10:00:00+00:00",
                source="vlm",
                entries=[
                    RevisionHistoryEntry(
                        block_id="b2",
                        action="update",
                        changed_fields=["text"],
                        reason="vlm rewrite",
                        before={"text": long_before},
                        after={"text": long_after},
                    ),
                    RevisionHistoryEntry(
                        block_id="b9",
                        action="delete",
                        changed_fields=[],
                        reason='deleted <img src=x onerror="window.__xss=4">',
                        before={
                            "block_type": "paragraph",
                            "text": 'Deleted hostile <img src=x onerror="window.__xss=4">',
                        },
                        after={},
                    ),
                ],
            ),
        ],
    )
    save_revision_history(work, history)
    pipeline = VideoScribePipeline(work_root=work_root)
    return pipeline.generate_report(JOB_ID, work_dir=work).path


_JS_CHECKS = r"""
(() => {
  "use strict";
  const results = [];
  const check = (name, cond, detail) => results.push({ name, ok: !!cond, detail: detail == null ? "" : String(detail) });
  const q = (sel) => document.querySelector(sel);
  const JOB = "job_phase4";
  const visibleBlocks = () => Array.from(document.querySelectorAll("#blocks article")).filter((el) => !el.hidden);

  check("import-button-visible", q("#importBtn") && q("#importBtn").getBoundingClientRect().width > 0);
  check("import-input-hidden", q("#importInput") && q("#importInput").type === "file" && q("#importInput").hidden === true);
  check("import-hook-present", typeof window.__VIDEO_SCRIBE_IMPORT_REVIEW__ === "function");
  check("export-hook-present", typeof window.__VIDEO_SCRIBE_EXPORT_REVIEW__ === "function");

  const badSchema = window.__VIDEO_SCRIBE_IMPORT_REVIEW__({ schema: "video-scribe-review/9.9", job_id: JOB, items: [] });
  check("import-bad-schema", badSchema.ok === false && badSchema.error === "bad-schema", JSON.stringify(badSchema));
  const badJob = window.__VIDEO_SCRIBE_IMPORT_REVIEW__({ schema: "video-scribe-review/1.1", job_id: "other", items: [] });
  check("import-bad-job", badJob.ok === false && badJob.error === "bad-schema");
  const badJson = window.__VIDEO_SCRIBE_IMPORT_REVIEW__("{not json");
  check("import-bad-json", badJson.ok === false && badJson.error === "bad-json");
  check("import-never-throws", window.__VIDEO_SCRIBE_IMPORT_REVIEW__(null).ok === false);

  const polluted = window.__VIDEO_SCRIBE_IMPORT_REVIEW__(JSON.parse(JSON.stringify({
    schema: "video-scribe-review/1.1", job_id: JOB,
    items: [
      { block_id: "__proto__", status: "verified", polluted: "yes" },
      { block_id: "constructor", status: "flagged" },
      { block_id: "prototype", status: "flagged" },
      { block_id: "not-a-block", status: "flagged" }
    ]
  })));
  check("import-proto-rejected", polluted.ok === true && polluted.ignored === 4, JSON.stringify(polluted));
  check("import-no-proto-pollution", ({}).polluted === undefined && Object.prototype.polluted === undefined);

  const imported = window.__VIDEO_SCRIBE_IMPORT_REVIEW__({
    schema: "video-scribe-review/1.1", job_id: JOB,
    items: [
      { block_id: "b1", status: "verified" },
      { block_id: "b2", status: "flagged", note: "fix me" },
      { block_id: "unknown", status: "flagged" }
    ],
    actionable_items: [{ block_id: "b3", status: "noted", note: "check" }]
  });
  check("import-counts", imported.ok === true && imported.verified === 1 && imported.flagged === 1 && imported.noted === 2 && imported.ignored === 1, JSON.stringify(imported));
  check("import-marks-b1", q("#b-b1").classList.contains("is-verified"));
  check("import-marks-b2", q("#b-b2").classList.contains("is-flagged"));
  const noteRow = q("#b-b2 .note-row");
  check("import-note-open", noteRow && !noteRow.hidden && q("#b-b2 textarea").value === "fix me");
  const stored = JSON.parse(localStorage.getItem("vs_review_" + JOB) || "{}");
  check("import-persisted", stored.b2 && stored.b2.s === "flagged" && stored.b2.n === "fix me");

  window.__VIDEO_SCRIBE_IMPORT_REVIEW__({ schema: "video-scribe-review/1.0", job_id: JOB, items: [{ block_id: "b1", status: "flagged" }] });
  check("import-replaces-state", q("#b-b1").classList.contains("is-flagged") && !q("#b-b1").classList.contains("is-verified") && !q("#b-b2").classList.contains("is-flagged"));

  const xssNote = '<img src=x onerror="window.__noteXss=1">';
  window.__VIDEO_SCRIBE_IMPORT_REVIEW__({ schema: "video-scribe-review/1.1", job_id: JOB, items: [{ block_id: "b2", status: "noted", note: xssNote }] });
  check("note-text-only", q("#b-b2 .note-row img") === null && window.__noteXss === undefined);
  check("note-value-literal", q("#b-b2 textarea").value === xssNote);

  const revisedPill = q('[data-filter="revised"]');
  check("revised-filter-present", !!revisedPill, revisedPill && revisedPill.textContent);
  check("revised-filter-count", revisedPill && revisedPill.lastChild.textContent === "3", revisedPill && revisedPill.textContent);
  if (revisedPill) revisedPill.click();
  const revisedVisible = visibleBlocks();
  check("revised-filter-works", revisedVisible.length === 3 && revisedVisible.every((el) => !!el.querySelector(".badge.rev")), String(revisedVisible.length));
  const allPill = q('[data-filter="all"]');
  if (allPill) allPill.click();

  const badge = q("#b-b2 .badge.rev");
  check("revised-badge", !!badge && badge.textContent.includes("刚修订"));
  const banner = q("#b-b2 .rev-banner");
  check("revised-banner", !!banner && banner.textContent.includes("变更") && banner.textContent.includes("text") && banner.textContent.includes("typo"), banner && banner.textContent);
  check("revised-banner-xss", !!banner && banner.querySelector("img") === null && window.__xss === undefined);

  const layoutOk = () => {
    const topbar = q(".topbar").getBoundingClientRect();
    const btn = q("#importBtn").getBoundingClientRect();
    const exp = q("#exportBtn").getBoundingClientRect();
    return btn.width > 0 && btn.right <= topbar.right + 1 && btn.left >= topbar.left - 1 &&
      btn.top >= topbar.top - 1 && btn.bottom <= topbar.bottom + 1 &&
      exp.right <= topbar.right + 1 && document.documentElement.scrollWidth <= 1441;
  };
  check("layout-zh-1440", layoutOk(), String(document.documentElement.scrollWidth));

  q("#langBtn").click();
  check("lang-switch-revised-filter", /Revised/.test(q('[data-filter="revised"]').textContent));
  check("lang-switch-revised-badge", q("#b-b2 .badge.rev").textContent.includes("Revised"));
  check("lang-switch-changed-fields", q("#b-b2 .rev-banner").textContent.includes("changed"));
  check("layout-en-1440", layoutOk(), String(document.documentElement.scrollWidth));

  window.confirm = () => true;
  q("#resetBtn").click();
  const afterReset = JSON.parse(localStorage.getItem("vs_review_" + JOB) || "{}");
  check("reset-clears-review", Object.keys(afterReset).length === 0 && !q("#b-b1").classList.contains("is-flagged"));
  check("reset-keeps-revision-pill", !!q('[data-filter="revised"]'));
  check("reset-keeps-revision-banner", !!q("#b-b2 .rev-banner"));

  const out = document.createElement("pre");
  out.id = "vs-results";
  out.textContent = JSON.stringify(results);
  document.body.appendChild(out);
})();
"""


@pytest.mark.skipif(_headless_browser() is None, reason="no headless Chromium/Edge available")
def test_report_revision_import_and_layout_dom(tmp_path: Path) -> None:
    report = _build_report(tmp_path)
    results = _run_headless(report, _JS_CHECKS, tmp_path)
    failures = [entry for entry in results if not entry["ok"]]
    assert not failures, failures
    assert len(results) >= 25
    assert {
        "import-button-visible",
        "import-input-hidden",
        "import-hook-present",
        "import-bad-schema",
        "import-bad-job",
        "import-proto-rejected",
        "import-no-proto-pollution",
        "import-counts",
        "import-marks-b2",
        "import-replaces-state",
        "note-text-only",
        "revised-filter-present",
        "revised-filter-works",
        "revised-badge",
        "revised-banner",
        "revised-banner-xss",
        "layout-zh-1440",
        "lang-switch-revised-filter",
        "layout-en-1440",
        "reset-clears-review",
    } <= {entry["name"] for entry in results}


def test_report_has_no_external_requests_or_unsafe_html(tmp_path: Path) -> None:
    report = _build_report(tmp_path)
    text = report.read_text(encoding="utf-8")
    lowered = text.lower()
    assert '<script src="http' not in lowered
    assert "<script src='http" not in lowered
    assert '<link href="http' not in lowered
    assert 'src="http' not in lowered
    assert 'url("http' not in lowered
    assert "@import" not in lowered
    assert "innerHTML" not in text
    assert "insertAdjacentHTML" not in text
    assert "outerHTML" not in text
    assert "new Function" not in text
    assert "eval(" not in text
    assert "<img src=x onerror" not in text
    assert "16 * 1024 * 1024" in text
    assert 'data-act="toggle-diff"' in text
    assert 'id="revDrawer"' in text
    assert "computeLineDiff" in text


_JS_REVISION_CHECKS = r"""
(() => {
  "use strict";
  const results = [];
  const check = (name, cond, detail) => results.push({ name, ok: !!cond, detail: detail == null ? "" : String(detail) });
  const q = (sel) => document.querySelector(sel);

  const drawer = q("#revDrawer");
  check("rev-drawer-visible", !!drawer && drawer.hidden === false);
  check("rev-drawer-title", /修订历史/.test(q("#revDrawerTitle").textContent), q("#revDrawerTitle").textContent);
  const recs = [...document.querySelectorAll("#revList > .rev-rec")];
  check("rev-drawer-records", recs.length === 2, String(recs.length));
  check("rev-drawer-newest-first", !!recs[0] && recs[0].querySelector(".rev-rec-id").textContent === "rev_0002",
    recs[0] && recs[0].querySelector(".rev-rec-id").textContent);
  check("rev-drawer-source-badges", !!recs[0] && recs[0].querySelector(".badge").textContent === "VLM" &&
    !!recs[1] && recs[1].querySelector(".badge").textContent === "补丁");

  const del = q("#revList .rev-entry.is-delete");
  check("rev-delete-badge", !!del && del.querySelector(".badge.rev-del").textContent === "已删除");
  check("rev-delete-excerpt", !!del && del.querySelector(".rev-entry-before").textContent.includes("Deleted hostile"));
  check("rev-drawer-inert", q("#revList script") === null && q("#revList img") === null && window.__xss === undefined);

  const b2 = q("#b-b2");
  const countBadge = b2.querySelector(".rev-banner .badge.rev-count");
  check("rev-count-badge", !!countBadge && countBadge.textContent.includes("2"), countBadge && countBadge.textContent);
  check("rev-b3-single-count", q("#b-b3 .rev-banner .badge.rev-count") === null);
  check("rev-reason-inert", b2.querySelector(".rev-banner script") === null && window.__xss === undefined);

  /* P1-1: a normal (<=250 line) LCS diff must yield is-eq / is-del / is-add lines. */
  const b1 = q("#b-b1");
  const toggle1 = b1 && b1.querySelector('[data-act="toggle-diff"]');
  check("rev-lcs-toggle", !!toggle1 && toggle1.getAttribute("aria-expanded") === "false");
  if (toggle1) toggle1.click();
  const diff1 = b1 && b1.querySelector(".rev-diff");
  const eqTexts = diff1 ? [...diff1.querySelectorAll(".diff-line.is-eq .diff-txt")].map((el) => el.textContent) : [];
  const delTexts = diff1 ? [...diff1.querySelectorAll(".diff-line.is-del .diff-txt")].map((el) => el.textContent) : [];
  const addTexts = diff1 ? [...diff1.querySelectorAll(".diff-line.is-add .diff-txt")].map((el) => el.textContent) : [];
  check("rev-lcs-expanded", !!diff1 && diff1.hidden === false);
  check("rev-lcs-eq", eqTexts.includes("keep alpha") && eqTexts.includes("tail shared"), eqTexts.join(" | "));
  check("rev-lcs-del", delTexts.includes("old line"), delTexts.join(" | "));
  check("rev-lcs-add", addTexts.includes("new line"), addTexts.join(" | "));
  check("rev-lcs-small", eqTexts.length >= 3 && delTexts.length === 1 && addTexts.length === 1,
    eqTexts.length + "/" + delTexts.length + "/" + addTexts.length);

  const toggle = b2.querySelector('[data-act="toggle-diff"]');
  const diff = b2.querySelector(".rev-diff");
  check("rev-toggle-visible", !!toggle && toggle.textContent.trim() === "查看改动" && toggle.getAttribute("aria-expanded") === "false");
  check("rev-diff-collapsed", !!diff && diff.hidden === true);
  if (toggle) toggle.click();
  check("rev-diff-expanded", !!diff && diff.hidden === false && toggle.getAttribute("aria-expanded") === "true" &&
    toggle.textContent.trim() === "收起改动");
  const delLines = b2.querySelectorAll(".rev-diff .diff-line.is-del").length;
  const addLines = b2.querySelectorAll(".rev-diff .diff-line.is-add").length;
  check("rev-diff-bounded-fallback", delLines === 300 && addLines === 300, delLines + "/" + addLines);
  check("rev-diff-inert", b2.querySelector(".rev-diff script") === null && b2.querySelector(".rev-diff img") === null &&
    window.__xss === undefined);
  check("rev-diff-literal", b2.querySelector(".rev-diff").textContent.includes("<scr" + "ipt>alert(1)</scr" + "ipt>"));

  const b3 = q("#b-b3");
  const toggle3 = b3.querySelector('[data-act="toggle-diff"]');
  check("rev-bbox-toggle", !!toggle3);
  if (toggle3) toggle3.click();
  const diff3 = b3.querySelector(".rev-diff");
  const beforeChip = diff3 && diff3.querySelector(".rev-chip.is-before");
  const afterChip = diff3 && diff3.querySelector(".rev-chip.is-after");
  check("rev-bbox-before", !!beforeChip && /x1: 0\.20/.test(beforeChip.textContent), beforeChip && beforeChip.textContent);
  check("rev-bbox-after", !!afterChip && /x1: 0\.10/.test(afterChip.textContent), afterChip && afterChip.textContent);
  check("rev-bbox-arrow", !!diff3 && diff3.querySelector(".rev-arrow").textContent === "→");

  /* P1-2: make the target genuinely collapsed before testing the drawer jump. */
  if (toggle3) toggle3.click();
  check("rev-bbox-collapsed-first", !!diff3 && diff3.hidden === true &&
    toggle3.getAttribute("aria-expanded") === "false");
  const flaggedFilter = q('[data-filter="flagged"]');
  check("rev-filter-pill", !!flaggedFilter);
  if (flaggedFilter) flaggedFilter.click();
  check("rev-drawer-jump-filter-active", q("#b-b3").hidden === true);

  const b3Btn = [...document.querySelectorAll("#revList [data-rev-target]")]
    .find((el) => el.dataset.revTarget === "b3");
  check("rev-drawer-update-entry", !!b3Btn);
  if (b3Btn) b3Btn.click();
  check("rev-drawer-jump", q("#b-b3").classList.contains("is-active") && q("#b-b3").hidden === false);
  check("rev-drawer-jump-clears-filter", q("#b-b3").hidden === false);
  check("rev-drawer-auto-expand", b3.querySelector(".rev-diff").hidden === false &&
    b3.querySelector('[data-act="toggle-diff"]').getAttribute("aria-expanded") === "true");

  q("#langBtn").click();
  const b2en = q("#b-b2"), b3en = q("#b-b3");
  check("rev-lang-preserves-b2", b2en.querySelector(".rev-diff").hidden === false &&
    b2en.querySelector('[data-act="toggle-diff"]').textContent.trim() === "Hide Diff");
  check("rev-lang-preserves-b3", b3en.querySelector(".rev-diff").hidden === false);
  check("rev-lang-diff-field", b2en.querySelector(".rev-diff .rev-diff-f").textContent.trim() === "text");
  check("rev-lang-drawer", /Revision History/.test(q("#revDrawerTitle").textContent) &&
    /Deleted/.test(q("#revList .badge.rev-del").textContent), q("#revDrawerTitle").textContent);

  const out = document.createElement("pre");
  out.id = "vs-results";
  out.textContent = JSON.stringify(results);
  document.body.appendChild(out);
})();
"""


@pytest.mark.skipif(_headless_browser() is None, reason="no headless Chromium/Edge available")
def test_report_revision_diff_and_drawer_dom(tmp_path: Path) -> None:
    report = _build_revision_diff_report(tmp_path)
    results = _run_headless(report, _JS_REVISION_CHECKS, tmp_path)
    failures = [entry for entry in results if not entry["ok"]]
    assert not failures, failures
    assert {
        "rev-drawer-visible",
        "rev-drawer-records",
        "rev-drawer-newest-first",
        "rev-delete-badge",
        "rev-delete-excerpt",
        "rev-drawer-inert",
        "rev-count-badge",
        "rev-toggle-visible",
        "rev-diff-expanded",
        "rev-diff-bounded-fallback",
        "rev-diff-inert",
        "rev-diff-literal",
        "rev-lcs-toggle",
        "rev-lcs-expanded",
        "rev-lcs-eq",
        "rev-lcs-del",
        "rev-lcs-add",
        "rev-lcs-small",
        "rev-bbox-before",
        "rev-bbox-after",
        "rev-bbox-collapsed-first",
        "rev-drawer-jump-filter-active",
        "rev-drawer-jump",
        "rev-drawer-jump-clears-filter",
        "rev-drawer-auto-expand",
        "rev-lang-preserves-b2",
        "rev-lang-preserves-b3",
        "rev-lang-drawer",
    } <= {entry["name"] for entry in results}


_UNREVISED_JS = r"""
(() => {
  "use strict";
  const results = [];
  const check = (name, cond) => results.push({ name, ok: !!cond, detail: "" });
  check("rev-drawer-hidden", document.querySelector("#revDrawer").hidden === true);
  check("rev-drawer-empty", document.querySelector("#revList").children.length === 0);
  check("rev-no-banner", document.querySelector(".rev-banner") === null);
  const out = document.createElement("pre");
  out.id = "vs-results";
  out.textContent = JSON.stringify(results);
  document.body.appendChild(out);
})();
"""


@pytest.mark.skipif(_headless_browser() is None, reason="no headless Chromium/Edge available")
def test_unrevised_report_hides_revision_drawer(tmp_path: Path) -> None:
    work_root, work, _ = _make_job(tmp_path, history=False)
    report = VideoScribePipeline(work_root=work_root).generate_report(JOB_ID, work_dir=work).path
    results = _run_headless(report, _UNREVISED_JS, tmp_path)
    failures = [entry for entry in results if not entry["ok"]]
    assert not failures, failures
    assert {entry["name"] for entry in results} == {"rev-drawer-hidden", "rev-drawer-empty", "rev-no-banner"}
