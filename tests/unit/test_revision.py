"""Unit tests for the Phase 4 offline revision loop."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from video_scribe.config import RecognitionConfig
from video_scribe.revision import (
    REVISION_HISTORY_SCHEMA,
    REVISION_PLAN_SCHEMA,
    BlockPatch,
    BlockPatchFields,
    OpenAIBlockReviser,
    RevisionCache,
    RevisionError,
    RevisionHistory,
    RevisionHistoryEntry,
    RevisionPatch,
    RevisionRequest,
    apply_patch_to_document,
    build_revision_plan,
    cache_key,
    extract_actionable_items,
    load_review_document,
    load_revision_history,
    load_revision_patch,
    record_revision,
    save_revision_history,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    FigureType,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord


def _document(*blocks: DocumentBlock, job_id: str = "job_test") -> MergedDocument:
    return MergedDocument(job_id=job_id, source_video="demo.mp4", blocks=list(blocks))


def _block(
    block_id: str,
    block_type: BlockType = BlockType.PARAGRAPH,
    text: str = "",
    **kwargs: object,
) -> DocumentBlock:
    return DocumentBlock(block_id=block_id, block_type=block_type, text=text, **kwargs)


def _review(
    *items: dict[str, object],
    actionable: tuple[dict[str, object], ...] = (),
    schema: str = "video-scribe-review/1.1",
    job_id: str = "job_test",
) -> dict[str, object]:
    return {
        "schema": schema,
        "job_id": job_id,
        "items": list(items),
        "actionable_items": list(actionable),
    }


def _keyframe(work: Path, index: int, *, name: str | None = None) -> KeyframeRecord:
    filename = name or f"kf_{index:05d}.png"
    image = work / "keyframes" / filename
    image.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (100, 50), (index * 20, 30, 40)).save(image)
    return KeyframeRecord(
        frame_id=f"kf_{index:05d}",
        seq_index=index,
        timestamp_sec=float(index),
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(image),
        width=100,
        height=50,
    )


def _patch(*edits: dict[str, object], job_id: str = "job_test") -> RevisionPatch:
    return RevisionPatch.model_validate(
        {"schema": "video-scribe-revision-patch/1.0", "job_id": job_id, "edits": list(edits)}
    )


# ---------------------------------------------------------------- review models
def test_review_document_accepts_both_schemas_and_alias() -> None:
    for schema in ("video-scribe-review/1.0", "video-scribe-review/1.1"):
        review = load_review_document(_review(schema=schema))
        assert review.schema_id == schema
        assert review.job_id == "job_test"


def test_review_document_rejects_unknown_schema_and_empty_job() -> None:
    with pytest.raises(RevisionError):
        load_review_document(_review(schema="video-scribe-review/2.0"))
    with pytest.raises(RevisionError):
        load_review_document(_review(job_id="   "))


def test_review_document_ignores_extra_fields() -> None:
    raw = _review({"block_id": "b1", "status": "flagged", "future": 1})
    raw["extra"] = {"x": 1}
    review = load_review_document(raw)
    assert review.items[0].block_id == "b1"


def test_review_item_requires_non_empty_block_id() -> None:
    with pytest.raises(RevisionError):
        load_review_document(_review({"block_id": "  ", "status": "flagged"}))


def test_load_review_document_from_file(tmp_path: Path) -> None:
    path = tmp_path / "review.json"
    path.write_text(json.dumps(_review({"block_id": "b1", "status": "flagged"})), "utf-8")
    assert load_review_document(str(path)).items[0].block_id == "b1"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(RevisionError):
        load_review_document(path)


def test_extract_actionable_items_merges_and_dedupes() -> None:
    review = load_review_document(
        _review(
            {"block_id": "b1", "status": "flagged", "note": ""},
            {"block_id": "b2", "status": "verified", "note": "looks fine"},
            {"block_id": "b3", "status": "verified"},
            {"block_id": "b4", "status": None, "note": "  "},
            actionable=(
                {"block_id": "b1", "status": "noted", "note": "from actionable"},
                {"block_id": "b5", "status": "verified", "note": "double checked"},
            ),
        )
    )
    items = extract_actionable_items(review)
    assert [item.block_id for item in items] == ["b1", "b5", "b2"]
    merged = {item.block_id: item for item in items}
    assert merged["b1"].status == "flagged"
    assert merged["b1"].note == "from actionable"
    assert merged["b5"].status == "verified"
    assert merged["b5"].note == "double checked"
    assert merged["b2"].note == "looks fine"


def test_extract_actionable_items_keeps_richer_note() -> None:
    items = extract_actionable_items(
        load_review_document(
            _review(
                {"block_id": "b1", "status": "flagged", "note": "first"},
                actionable=({"block_id": "b1", "status": "verified", "note": ""},),
            )
        )
    )
    assert items[0].status == "flagged"
    assert items[0].note == "first"


# ----------------------------------------------------------------------- plan
def test_build_revision_plan_orders_and_reports_missing(tmp_path: Path) -> None:
    work = tmp_path / "job"
    document = _document(
        _block("b1", BlockType.HEADING, "Intro"),
        _block("b2", BlockType.PARAGRAPH, "Body text"),
        _block("b3", BlockType.TABLE, "Table"),
    )
    review = load_review_document(
        _review(
            {"block_id": "b3", "status": "flagged", "note": "merge cells"},
            {"block_id": "nope", "status": "flagged"},
            {"block_id": "b1", "status": "flagged", "note": "title"},
            {"block_id": "b2", "status": "verified"},
        )
    )
    plan = build_revision_plan(
        job_id="job_test",
        work_dir=work,
        review_path="review.json",
        document=document,
        review=review,
        generated_at="2026-01-01T00:00:00+00:00",
    )
    assert plan.schema_id == REVISION_PLAN_SCHEMA
    assert [target.block_id for target in plan.targets] == ["b1", "b3"]
    assert plan.summary.total_actionable == 3
    assert plan.summary.matched_blocks == 2
    assert plan.summary.missing_block_ids == ["nope"]
    assert plan.targets[1].context_before is not None
    assert plan.targets[1].context_before.block_id == "b2"
    assert plan.targets[0].context_after.block_id == "b2"
    payload = plan.model_dump(mode="json", by_alias=True)
    assert payload["schema"] == REVISION_PLAN_SCHEMA
    assert "schema_id" not in payload


def test_build_revision_plan_rejects_job_mismatch(tmp_path: Path) -> None:
    with pytest.raises(RevisionError, match="does not match"):
        build_revision_plan(
            job_id="job_other",
            work_dir=tmp_path,
            review_path="r.json",
            document=_document(_block("b1")),
            review=load_review_document(_review({"block_id": "b1", "status": "flagged"})),
        )


def test_build_revision_plan_orders_keyframes_and_drops_unsafe(tmp_path: Path) -> None:
    work = tmp_path / "job"
    good = _keyframe(work, 1)
    second = _keyframe(work, 2)
    outside = tmp_path / "outside.png"
    Image.new("RGB", (100, 50), (1, 2, 3)).save(outside)
    outside_record = KeyframeRecord(
        frame_id="kf_00003",
        seq_index=3,
        timestamp_sec=3.0,
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(outside),
        width=100,
        height=50,
    )
    missing_record = KeyframeRecord(
        frame_id="kf_00009",
        seq_index=9,
        timestamp_sec=9.0,
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(work / "keyframes" / "absent.png"),
        width=100,
        height=50,
    )
    block = _block(
        "b1",
        BlockType.FIGURE,
        figure_frame_id=second.frame_id,
        provenance=ProvenanceRef(
            frame_ids=[good.frame_id, outside_record.frame_id, "kf_00009"],
            timestamp_start=61.25,
            timestamp_end=62.0,
            batch_id="batch_0002",
        ),
    )
    plan = build_revision_plan(
        job_id="job_test",
        work_dir=work,
        review_path="r.json",
        document=_document(block),
        review=load_review_document(
            _review(
                {
                    "block_id": "b1",
                    "status": "flagged",
                    "frame_ids": [good.frame_id],
                }
            )
        ),
        keyframes=[good, second, outside_record, missing_record],
    )
    target = plan.targets[0]
    assert target.keyframe_paths == [str(Path(second.image_path)), str(Path(good.image_path))]
    assert target.figure_frame_id == second.frame_id
    assert target.timestamp_label == "01:01.2"
    assert target.batch_id == "batch_0002"
    assert plan.summary.affected_batches == ["batch_0002"]
    assert target.current_block["block_id"] == "b1"


def test_build_revision_plan_contains_figure_asset(tmp_path: Path) -> None:
    work = tmp_path / "job"
    (work / "assets").mkdir(parents=True)
    inside = work / "assets" / "fig_001.png"
    Image.new("RGB", (10, 10)).save(inside)
    outside = tmp_path / "fig_evil.png"
    Image.new("RGB", (10, 10)).save(outside)

    good = _block("b1", BlockType.FIGURE, figure_asset_path="assets/fig_001.png")
    plan = build_revision_plan(
        job_id="job_test",
        work_dir=work,
        review_path="r.json",
        document=_document(good),
        review=load_review_document(_review({"block_id": "b1", "status": "flagged"})),
    )
    assert plan.targets[0].figure_asset_path == str(inside)

    escape = _block("b2", BlockType.FIGURE, figure_asset_path=str(outside))
    plan = build_revision_plan(
        job_id="job_test",
        work_dir=work,
        review_path="r.json",
        document=_document(escape),
        review=load_review_document(_review({"block_id": "b2", "status": "flagged"})),
    )
    assert plan.targets[0].figure_asset_path is None


# ------------------------------------------------------------- patch modelling
def test_block_patch_fields_reject_explicit_null() -> None:
    for name in (
        "block_type",
        "text",
        "table_headers",
        "table_rows",
        "equation_display",
        "confidence",
    ):
        with pytest.raises(ValidationError, match="must not be null"):
            BlockPatchFields.model_validate({name: None})
    nullable = BlockPatchFields.model_validate({"heading_level": None, "text": "x"})
    assert nullable.provided() == {"heading_level", "text"}


def test_block_patch_fields_reject_unknown_and_forbidden() -> None:
    for name in ("block_id", "figure_asset_path", "provenance"):
        with pytest.raises(ValidationError):
            BlockPatchFields.model_validate({name: "x"})
    with pytest.raises(ValidationError):
        BlockPatchFields.model_validate({"confidence": 2})


def test_revision_patch_requires_edits() -> None:
    with pytest.raises(RevisionError):
        load_revision_patch({"schema": "video-scribe-revision-patch/1.0", "edits": []})
    with pytest.raises(RevisionError):
        load_revision_patch(_review({"block_id": "b1"}))


# ------------------------------------------------------------------ apply
def test_apply_updates_text_and_syncs_title(tmp_path: Path) -> None:
    document = _document(
        _block("b1", BlockType.HEADING, "Old title", heading_level=1),
        _block("b2", BlockType.PARAGRAPH, "Body"),
    )
    outcome = apply_patch_to_document(
        document,
        _patch(
            {"block_id": "b1", "fields": {"text": "New title"}, "reason": "rename"},
            {"block_id": "b2", "fields": {"text": "Body revised"}},
        ),
        work_dir=tmp_path,
    )
    assert outcome.applied_block_ids == ["b1", "b2"]
    assert outcome.document.blocks[0].text == "New title"
    assert outcome.document.blocks[1].text == "Body revised"
    assert outcome.document.title == "New title"
    assert outcome.changed_fields == {"b1": ["text"], "b2": ["text"]}


def test_apply_delete_removes_block_and_recomputes_title(tmp_path: Path) -> None:
    document = _document(
        _block("b1", BlockType.HEADING, "Only heading"),
        _block("b2", BlockType.PARAGRAPH, "Body"),
    )
    outcome = apply_patch_to_document(
        document, _patch({"block_id": "b1", "action": "delete"}), work_dir=tmp_path
    )
    assert [block.block_id for block in outcome.document.blocks] == ["b2"]
    assert outcome.deleted_block_ids == ["b1"]
    assert outcome.document.title == ""


def test_apply_validation_errors(tmp_path: Path) -> None:
    document = _document(_block("b1"))
    cases = [
        _patch({"block_id": "b1", "fields": {}}),
        _patch({"block_id": "b1"}),
        _patch({"block_id": "b1", "action": "delete", "fields": {"text": "x"}}),
        _patch({"block_id": "nope", "fields": {"text": "x"}}),
        _patch(
            {"block_id": "b1", "fields": {"text": "a"}},
            {"block_id": "b1", "fields": {"text": "b"}},
        ),
        _patch({"block_id": "b1", "fields": {"text": "a"}}, job_id="job_other"),
    ]
    for index, patch in enumerate(cases):
        with pytest.raises(RevisionError):
            apply_patch_to_document(document, patch, work_dir=tmp_path)
        assert not (tmp_path / "assets").exists(), index


def test_apply_rejects_figure_fields_on_non_figure(tmp_path: Path) -> None:
    document = _document(_block("b1"))
    for fields in (
        {"figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.5, "y2": 0.5}},
        {"figure_frame_id": "kf_00001"},
        {"mermaid_code": "flowchart TD\n A --> B"},
    ):
        with pytest.raises(RevisionError):
            apply_patch_to_document(
                document, _patch({"block_id": "b1", "fields": fields}), work_dir=tmp_path
            )


def test_apply_leaving_figure_clears_stale_fields(tmp_path: Path) -> None:
    document = _document(
        _block(
            "b1",
            BlockType.FIGURE,
            figure_type=FigureType.FLOWCHART,
            figure_frame_id="kf_00001",
            mermaid_code="flowchart TD\n A --> B",
            provenance=ProvenanceRef(frame_ids=["kf_00001"]),
        )
    )
    outcome = apply_patch_to_document(
        document,
        _patch({"block_id": "b1", "fields": {"block_type": "paragraph", "text": "was a figure"}}),
        work_dir=tmp_path,
    )
    block = outcome.document.blocks[0]
    assert block.block_type == BlockType.PARAGRAPH
    assert block.figure_type is None
    assert block.figure_frame_id is None
    assert block.mermaid_code is None


def test_apply_heading_defaults_and_mermaid_validation(tmp_path: Path) -> None:
    document = _document(
        _block("b1"),
        _block("b2", BlockType.FIGURE, figure_type=FigureType.DIAGRAM),
    )
    outcome = apply_patch_to_document(
        document,
        _patch(
            {"block_id": "b1", "fields": {"block_type": "heading", "text": "Title"}},
            {
                "block_id": "b2",
                "fields": {"mermaid_code": "flowchart TD\n A --> B"},
            },
        ),
        work_dir=tmp_path,
    )
    assert outcome.document.blocks[0].heading_level == 2
    assert outcome.document.title == "Title"
    with pytest.raises(RevisionError, match="Invalid mermaid_code"):
        apply_patch_to_document(
            document,
            _patch({"block_id": "b2", "fields": {"mermaid_code": "not mermaid"}}),
            work_dir=tmp_path,
        )


def test_apply_prunes_stale_mermaid_warning(tmp_path: Path) -> None:
    stale = "Cleared invalid mermaid_code on b1: bad"
    document = _document(_block("b1", BlockType.FIGURE, figure_type=FigureType.DIAGRAM))
    document = document.model_copy(update={"warnings": [stale, "keep me"]})
    outcome = apply_patch_to_document(
        document,
        _patch({"block_id": "b1", "fields": {"mermaid_code": "flowchart TD\n A --> B"}}),
        work_dir=tmp_path,
    )
    assert outcome.warnings == ["keep me"]


def test_apply_recrops_and_reuses_single_use_asset(tmp_path: Path) -> None:
    work = tmp_path
    (work / "assets").mkdir()
    Image.new("RGB", (20, 20), (0, 0, 0)).save(work / "assets" / "fig_001.png")
    frame = _keyframe(work, 1)
    document = _document(
        _block(
            "b1",
            BlockType.FIGURE,
            figure_asset_path="assets/fig_001.png",
            provenance=ProvenanceRef(frame_ids=[frame.frame_id]),
        )
    )
    outcome = apply_patch_to_document(
        document,
        _patch(
            {
                "block_id": "b1",
                "fields": {"figure_bbox": {"x1": 0.2, "y1": 0.2, "x2": 0.6, "y2": 0.8}},
            }
        ),
        work_dir=work,
        keyframes=[frame],
    )
    assert outcome.recropped_block_ids == ["b1"]
    assert outcome.document.blocks[0].figure_asset_path == "assets/fig_001.png"
    with Image.open(work / "assets" / "fig_001.png") as image:
        assert image.size == (40, 30)
    assert sorted(path.name for path in (work / "assets").iterdir()) == ["fig_001.png"]


def test_apply_allocates_unique_asset_names(tmp_path: Path) -> None:
    work = tmp_path
    (work / "assets").mkdir()
    Image.new("RGB", (20, 20), (0, 0, 0)).save(work / "assets" / "fig_001.png")
    frame = _keyframe(work, 1)
    shared = ProvenanceRef(frame_ids=[frame.frame_id])
    document = _document(
        _block("b1", BlockType.FIGURE, figure_asset_path="assets/fig_001.png", provenance=shared),
        _block("b2", BlockType.FIGURE, figure_asset_path="assets/fig_001.png", provenance=shared),
    )
    outcome = apply_patch_to_document(
        document,
        _patch(
            {"block_id": "b1", "fields": {"figure_bbox": {"x1": 0, "y1": 0, "x2": 0.5, "y2": 0.5}}},
            {"block_id": "b2", "fields": {"figure_bbox": {"x1": 0, "y1": 0, "x2": 1, "y2": 1}}},
        ),
        work_dir=work,
        keyframes=[frame],
    )
    assert outcome.document.blocks[0].figure_asset_path == "assets/fig_002.png"
    assert outcome.document.blocks[1].figure_asset_path == "assets/fig_003.png"
    assert sorted(path.name for path in (work / "assets").iterdir()) == [
        "fig_001.png",
        "fig_002.png",
        "fig_003.png",
    ]


def test_apply_recrop_rejects_unknown_or_escaped_frame(tmp_path: Path) -> None:
    work = tmp_path
    inside = _keyframe(work, 1)
    outside = tmp_path / "outside.png"
    Image.new("RGB", (20, 20)).save(outside)
    escaped = KeyframeRecord(
        frame_id="kf_00002",
        seq_index=2,
        timestamp_sec=2.0,
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(outside),
        width=20,
        height=20,
    )
    bbox = {"figure_bbox": {"x1": 0, "y1": 0, "x2": 0.5, "y2": 0.5}}
    for frame_id, keyframes in (
        ("kf_99999", [inside]),
        (escaped.frame_id, [inside, escaped]),
    ):
        document = _document(_block("b1", BlockType.FIGURE))
        with pytest.raises(RevisionError):
            apply_patch_to_document(
                document,
                _patch({"block_id": "b1", "fields": {"figure_frame_id": frame_id, **bbox}}),
                work_dir=work,
                keyframes=keyframes,
            )


def test_apply_recrop_requires_frame_when_clearing(tmp_path: Path) -> None:
    frame = _keyframe(tmp_path, 1)
    document = _document(
        _block(
            "b1",
            BlockType.FIGURE,
            provenance=ProvenanceRef(frame_ids=["kf_00001"]),
        )
    )
    with pytest.raises(RevisionError, match="requires"):
        apply_patch_to_document(
            document,
            _patch({"block_id": "b1", "fields": {"figure_frame_id": None}}),
            work_dir=tmp_path,
            keyframes=[frame],
        )


def test_apply_new_frame_without_bbox_is_rejected(tmp_path: Path) -> None:
    frame = _keyframe(tmp_path, 1)
    bbox = {"x1": 0.0, "y1": 0.0, "x2": 0.5, "y2": 0.5}
    documents = (
        # Original block has no bbox and the patch does not provide one.
        _document(_block("b1", BlockType.FIGURE, figure_type=FigureType.DIAGRAM)),
        # The patch explicitly clears the existing bbox while changing frame.
        _document(
            _block(
                "b1",
                BlockType.FIGURE,
                figure_type=FigureType.DIAGRAM,
                figure_bbox=bbox,
                figure_frame_id="kf_00001",
            )
        ),
    )
    field_sets = (
        {"figure_frame_id": frame.frame_id},
        {"figure_frame_id": frame.frame_id, "figure_bbox": None},
    )
    for document, fields in zip(documents, field_sets, strict=True):
        with pytest.raises(RevisionError, match="non-null figure_bbox"):
            apply_patch_to_document(
                document,
                _patch({"block_id": "b1", "fields": fields}),
                work_dir=tmp_path,
                keyframes=[frame],
            )
        assert not (tmp_path / "assets").exists()


def test_apply_dry_run_writes_nothing(tmp_path: Path) -> None:
    frame = _keyframe(tmp_path, 1)
    document = _document(
        _block("b1", BlockType.FIGURE, provenance=ProvenanceRef(frame_ids=[frame.frame_id]))
    )
    outcome = apply_patch_to_document(
        document,
        _patch(
            {"block_id": "b1", "fields": {"figure_bbox": {"x1": 0, "y1": 0, "x2": 0.5, "y2": 0.5}}}
        ),
        work_dir=tmp_path,
        keyframes=[frame],
        dry_run=True,
    )
    assert outcome.recropped_block_ids == ["b1"]
    assert not (tmp_path / "assets").exists()


def test_apply_phase_one_failure_writes_no_images(tmp_path: Path) -> None:
    frame = _keyframe(tmp_path, 1)
    document = _document(
        _block("b1", BlockType.FIGURE, provenance=ProvenanceRef(frame_ids=[frame.frame_id])),
        _block("b2", BlockType.FIGURE, figure_type=FigureType.DIAGRAM),
    )
    with pytest.raises(RevisionError):
        apply_patch_to_document(
            document,
            _patch(
                {
                    "block_id": "b1",
                    "fields": {
                        "figure_bbox": {"x1": 0, "y1": 0, "x2": 0.5, "y2": 0.5}
                    },
                },
                {"block_id": "b2", "fields": {"mermaid_code": "broken"}},
            ),
            work_dir=tmp_path,
            keyframes=[frame],
        )
    assert not (tmp_path / "assets").exists()


# ------------------------------------------------------------------- history
def test_history_roundtrip_and_revision_ids(tmp_path: Path) -> None:
    assert load_revision_history(tmp_path) is None
    entries = [RevisionHistoryEntry(block_id="b1", action="update", changed_fields=["text"])]
    history = record_revision(
        None,
        job_id="job_test",
        source="patch",
        review_path="review.json",
        entries=entries,
        applied_at="2026-01-01T00:00:00+00:00",
    )
    history = record_revision(
        history,
        job_id="job_test",
        source="vlm",
        review_path=None,
        entries=entries,
    )
    assert [record.revision_id for record in history.revisions] == ["rev_0001", "rev_0002"]
    path = save_revision_history(tmp_path, history)
    assert path.name == "revision_history.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema"] == REVISION_HISTORY_SCHEMA
    loaded = load_revision_history(tmp_path)
    assert loaded is not None
    assert loaded.revisions[1].source == "vlm"
    assert loaded.revisions[0].entries[0].changed_fields == ["text"]


def test_history_rejects_wrong_job_and_corruption(tmp_path: Path) -> None:
    history = RevisionHistory(schema=REVISION_HISTORY_SCHEMA, job_id="job_a", revisions=[])
    with pytest.raises(RevisionError, match="belongs to job"):
        record_revision(
            history,
            job_id="job_b",
            source="patch",
            review_path=None,
            entries=[],
        )
    (tmp_path / "revision_history.json").write_text("{oops", encoding="utf-8")
    with pytest.raises(RevisionError, match="Malformed JSON"):
        load_revision_history(tmp_path)


# --------------------------------------------------------------------- cache
def _cache_key(**overrides: object) -> str:
    values: dict[str, object] = {
        "job_id": "job_test",
        "block_id": "b1",
        "status": "flagged",
        "review_note": "fix",
        "model_name": "gpt-4o-mini",
        "current_block": {"block_id": "b1", "text": "hello"},
        "frame_ids": ["kf_00001"],
    }
    values.update(overrides)
    return cache_key(**values)  # type: ignore[arg-type]


def test_cache_key_is_stable_and_sensitive() -> None:
    baseline = _cache_key()
    assert baseline == _cache_key()
    assert len(baseline) == 64
    assert baseline != _cache_key(review_note="different")
    assert baseline != _cache_key(frame_ids=["kf_00002"])
    assert baseline != _cache_key(current_block={"block_id": "b1", "text": "other"})


def test_revision_cache_roundtrip_and_validation(tmp_path: Path) -> None:
    cache = RevisionCache(tmp_path, job_id="job_test")
    key = _cache_key()
    assert cache.get(key) is None
    cache.put(key, BlockPatch(block_id="b1", fields={"text": "new"}, reason="r"))
    loaded = cache.get(key)
    assert loaded is not None
    assert loaded.fields is not None
    assert loaded.fields.text == "new"
    payload = json.loads(cache.path.read_text(encoding="utf-8"))
    assert payload["schema"] == "video-scribe-revision-cache/1.0"
    assert payload["entries"][key]["block_id"] == "b1"

    other = RevisionCache(tmp_path, job_id="job_other")
    assert other.get(key) is None


def test_revision_cache_drops_invalid_entries(tmp_path: Path) -> None:
    cache = RevisionCache(tmp_path, job_id="job_test")
    key = _cache_key()
    cache.path.write_text(
        json.dumps(
            {
                "schema": "video-scribe-revision-cache/1.0",
                "job_id": "job_test",
                "entries": {key: {"block_id": "b1", "fields": {"block_id": "x"}}},
            }
        ),
        encoding="utf-8",
    )
    assert cache.get(key) is None


# ----------------------------------------------------------------- reviser
class _StubResponse:
    def __init__(self, *, status_code: int = 200, body: object = None) -> None:
        self.status_code = status_code
        self.text = "server echoed Bearer sk-secret-test-key"
        self._body = body

    def json(self) -> object:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _StubClient:
    def __init__(
        self, *, error: Exception | None = None, response: _StubResponse | None = None
    ) -> None:
        self.error = error
        self.response = response

    def post(self, url: str, json: object) -> _StubResponse:
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response


def _revision_request() -> RevisionRequest:
    return RevisionRequest(
        job_id="job_test",
        block_id="b1",
        status="flagged",
        review_note="fix",
        block=_block("b1", BlockType.PARAGRAPH, "Original"),
        keyframe_paths=[],
        context_before="",
        context_after="",
        model_name="gpt-test",
    )


def _reviser(client: _StubClient) -> OpenAIBlockReviser:
    config = RecognitionConfig(api_key="sk-secret-test-key")
    return OpenAIBlockReviser(config, client=client)  # type: ignore[arg-type]


def test_reviser_wraps_http_errors_without_leaking_key() -> None:
    reviser = _reviser(_StubClient(error=httpx.ConnectError("boom")))
    with pytest.raises(RevisionError) as info:
        reviser(_revision_request())
    message = str(info.value)
    assert "ConnectError" in message
    assert "sk-secret-test-key" not in message
    assert "Bearer" not in message


def test_reviser_wraps_http_status_without_leaking_body() -> None:
    reviser = _reviser(_StubClient(response=_StubResponse(status_code=500)))
    with pytest.raises(RevisionError) as info:
        reviser(_revision_request())
    message = str(info.value)
    assert "HTTP 500" in message
    assert "sk-secret-test-key" not in message
    assert "Bearer" not in message


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        (json.JSONDecodeError("bad", "", 0), "not valid JSON"),
        (ValueError("bad"), "not valid JSON"),
        ([], "JSON object"),
        ({"choices": []}, "no choices"),
        ({"choices": ["nope"]}, "no text content"),
    ],
)
def test_reviser_wraps_malformed_responses(body: object, needle: str) -> None:
    reviser = _reviser(_StubClient(response=_StubResponse(body=body)))
    with pytest.raises(RevisionError, match=needle):
        reviser(_revision_request())


# ------------------------------------------------- revision field snapshots (4.1)
def test_outcome_snapshots_only_changed_update_fields(tmp_path: Path) -> None:
    document = _document(_block("b1", text="Old body"), _block("b2", text="Keep"))
    outcome = apply_patch_to_document(
        document,
        _patch({"block_id": "b1", "fields": {"text": "New body"}, "reason": "fix"}),
        work_dir=tmp_path,
    )
    assert outcome.before_snapshots == {"b1": {"text": "Old body"}}
    assert outcome.after_snapshots == {"b1": {"text": "New body"}}


def test_outcome_snapshots_structured_figure_fields(tmp_path: Path) -> None:
    frame = _keyframe(tmp_path, 1)
    document = _document(
        _block(
            "b1",
            BlockType.FIGURE,
            figure_type=FigureType.DIAGRAM,
            figure_frame_id=frame.frame_id,
            figure_bbox={"x1": 0.2, "y1": 0.2, "x2": 0.8, "y2": 0.8},
            provenance=ProvenanceRef(frame_ids=[frame.frame_id]),
        )
    )
    outcome = apply_patch_to_document(
        document,
        _patch(
            {
                "block_id": "b1",
                "fields": {"figure_bbox": {"x1": 0.1, "y1": 0.1, "x2": 0.7, "y2": 0.9}},
            }
        ),
        work_dir=tmp_path,
        keyframes=[frame],
    )
    assert outcome.before_snapshots["b1"]["figure_bbox"]["x1"] == 0.2
    assert outcome.after_snapshots["b1"]["figure_bbox"]["x1"] == 0.1
    assert set(outcome.after_snapshots["b1"]["figure_bbox"]) == {"x1", "y1", "x2", "y2"}


def test_outcome_delete_snapshot_uses_compact_summary(tmp_path: Path) -> None:
    document = _document(
        _block(
            "b1",
            text="Gone body",
            provenance=ProvenanceRef(frame_ids=["kf_00001"], batch_id="batch_0001"),
        )
    )
    outcome = apply_patch_to_document(
        document, _patch({"block_id": "b1", "action": "delete"}), work_dir=tmp_path
    )
    assert outcome.before_snapshots == {
        "b1": {
            "block_type": "paragraph",
            "text": "Gone body",
            "batch_id": "batch_0001",
            "frame_ids": ["kf_00001"],
        }
    }
    assert outcome.after_snapshots == {"b1": {}}


def test_snapshot_truncates_oversized_strings(tmp_path: Path) -> None:
    oversized = "A" * 9000
    document = _document(_block("b1", text="short"))
    outcome = apply_patch_to_document(
        document,
        _patch({"block_id": "b1", "fields": {"text": oversized}}),
        work_dir=tmp_path,
    )
    snapshot = outcome.after_snapshots["b1"]["text"]
    assert len(snapshot) <= 8000
    assert snapshot.endswith("…[truncated]")


def test_record_revision_persists_before_after_snapshots(tmp_path: Path) -> None:
    history = RevisionHistory(schema=REVISION_HISTORY_SCHEMA, job_id="job_test")
    history = record_revision(
        history,
        job_id="job_test",
        source="patch",
        review_path=None,
        entries=[RevisionHistoryEntry(block_id="b1", action="update", changed_fields=["text"])],
        before_snapshots={"b1": {"text": "old"}},
        after_snapshots={"b1": {"text": "new"}},
    )
    save_revision_history(tmp_path, history)
    loaded = load_revision_history(tmp_path)
    assert loaded is not None
    entry = loaded.revisions[0].entries[0]
    assert entry.before == {"text": "old"}
    assert entry.after == {"text": "new"}


def test_legacy_history_without_snapshots_loads_with_empty_defaults(tmp_path: Path) -> None:
    payload = {
        "schema": REVISION_HISTORY_SCHEMA,
        "job_id": "job_test",
        "revisions": [
            {
                "revision_id": "rev_0001",
                "applied_at": "2026-01-01T00:00:00+00:00",
                "source": "patch",
                "review_path": None,
                "entries": [
                    {
                        "block_id": "b1",
                        "action": "update",
                        "changed_fields": ["text"],
                        "reason": "legacy",
                    }
                ],
            }
        ],
    }
    (tmp_path / "revision_history.json").write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_revision_history(tmp_path)
    assert loaded is not None
    entry = loaded.revisions[0].entries[0]
    assert entry.before == {}
    assert entry.after == {}

