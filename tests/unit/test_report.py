"""Unit tests for the Phase 3 offline interactive inspection report."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app as cli_app
from video_scribe.config import AppConfig
from video_scribe.export.report import (
    build_report_payload,
    export_inspection_report,
    format_timestamp_label,
)
from video_scribe.pipeline import PipelineError, VideoScribePipeline
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import (
    JobManifest,
    JobStatus,
    StageName,
    StitchDecision,
    StitchDecisionKind,
)
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    ROIBox,
    VideoMeta,
)
from video_scribe.state.store import JobStore

_DATA_RE = re.compile(
    r'<script id="vs-report-data" type="application/json">(.*?)</script>',
    re.DOTALL,
)


def _manifest(
    tmp_path: Path,
    *,
    stage: StageName = StageName.DONE,
    duration_sec: float = 120.0,
) -> JobManifest:
    return JobManifest(
        job_id="job_report",
        video_meta=VideoMeta(
            path=str(tmp_path / "video.mp4"),
            duration_sec=duration_sec,
            width=960,
            height=540,
            fps=30.0,
            avg_fps=30.0,
        ),
        current_stage=stage,
        status=JobStatus.COMPLETED if stage == StageName.DONE else JobStatus.RUNNING,
        roi=ROIBox(x=0, y=0, width=960, height=540, sticky_top_px=24, confidence=0.9),
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def _block(
    block_id: str,
    block_type: BlockType,
    *,
    text: str = "",
    batch_id: str | None = None,
    frames: tuple[str, ...] = (),
    confidence: float = 1.0,
    figure_asset_path: str | None = None,
    mermaid_code: str | None = None,
) -> DocumentBlock:
    return DocumentBlock(
        block_id=block_id,
        block_type=block_type,
        text=text,
        confidence=confidence,
        figure_asset_path=figure_asset_path,
        mermaid_code=mermaid_code,
        provenance=ProvenanceRef(
            frame_ids=list(frames),
            timestamp_start=0.0,
            timestamp_end=0.0,
            batch_id=batch_id,
        ),
    )


def _document() -> MergedDocument:
    blocks = [
        _block(
            "b_head",
            BlockType.HEADING,
            text="Heading",
            batch_id="batch_0000",
            frames=("kf_00000",),
        ),
        _block(
            "b_para",
            BlockType.PARAGRAPH,
            text="Paragraph across batches",
            batch_id="batch_0000",
            frames=("kf_00000", "kf_00001"),
        ),
        _block(
            "b_mid",
            BlockType.PARAGRAPH,
            text="Middle",
            batch_id="batch_0001",
            frames=("kf_00002",),
        ),
        _block(
            "b_fig",
            BlockType.FIGURE,
            text="Figure caption",
            batch_id="batch_0002",
            frames=("kf_00003",),
            figure_asset_path="fig.png",
        ),
        _block(
            "b_tail",
            BlockType.TABLE,
            text="",
            batch_id="batch_0003",
            frames=("kf_00004",),
        ),
    ]
    # Strip provenance entirely for the "empty provenance" block.
    blocks.append(DocumentBlock(block_id="b_empty", block_type=BlockType.PARAGRAPH, text="void"))
    return MergedDocument(
        job_id="job_report",
        title="Report title",
        source_video="runs/input/sample.mp4",
        detected_mode=MotionMode.SCROLL,
        blocks=blocks,
        total_batches=4,
        total_keyframes=5,
        deduplicated_blocks=2,
        healed_boundaries=1,
        warnings=["document level warning"],
    )


def _decisions() -> list[StitchDecision]:
    return [
        StitchDecision(
            left_batch_id="batch_0000",
            right_batch_id="batch_0001",
            kind=StitchDecisionKind.HEALED_SPLIT,
            similarity_score=1.0,
            dropped_right_blocks=1,
            merged_boundary_block=True,
            detail="healed paragraph",
        ),
        StitchDecision(
            left_batch_id="batch_0001",
            right_batch_id="batch_0002",
            kind=StitchDecisionKind.EXACT_DEDUP,
            similarity_score=1.0,
            dropped_right_blocks=1,
        ),
        StitchDecision(
            left_batch_id="batch_0002",
            right_batch_id="batch_0003",
            kind=StitchDecisionKind.NO_OVERLAP,
            similarity_score=0.0,
            dropped_right_blocks=0,
        ),
    ]


def _keyframe(
    index: int,
    timestamp_sec: float,
    image_path: Path,
    *,
    width: int = 120,
    height: int = 68,
) -> KeyframeRecord:
    return KeyframeRecord(
        frame_id=f"kf_{index:05d}",
        seq_index=index,
        timestamp_sec=timestamp_sec,
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE
        if index
        else FrameTriggerKind.INITIAL,
        image_path=str(image_path),
        width=width,
        height=height,
        sharpness=100.0 + index,
        scroll_dy_from_prev=0.0 if index == 0 else 100.0,
    )


def _write_image(path: Path, size: tuple[int, int] = (120, 68)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (245, 245, 240)).save(path)


def _extract_payload(html: str) -> dict[str, object]:
    match = _DATA_RE.search(html)
    assert match is not None, "report data script tag missing"
    return json.loads(match.group(1))


# --------------------------------------------------------------- timestamps


def test_format_timestamp_label() -> None:
    assert format_timestamp_label(0.0) == "00:00.0"
    assert format_timestamp_label(4.25) == "00:04.2"
    assert format_timestamp_label(63.2) == "01:03.2"
    assert format_timestamp_label(59.96) == "01:00.0"
    assert format_timestamp_label(3661.5) == "1:01:01.5"
    assert format_timestamp_label(-5.0) == "00:00.0"


# --------------------------------------------------------------- payload


def test_build_report_payload_maps_seams_and_risk_tags() -> None:
    payload = build_report_payload(
        _document(),
        manifest=_manifest(Path("/tmp")),
        stitch_decisions=_decisions(),
        generated_at="2026-11-27T16:45:00+00:00",
    )

    assert payload["schema_version"] == "1.0"
    assert payload["generated_at"] == "2026-11-27T16:45:00+00:00"
    job = payload["job"]
    assert job["job_id"] == "job_report"
    assert job["resolution"] == "960x540"
    assert job["detected_mode"] == "scroll"
    assert job["roi"]["sticky_top_px"] == 24
    assert payload["warnings"] == ["document level warning"]

    stats = payload["stats"]
    assert stats["total_blocks"] == 6
    assert stats["seam_count"] == 3
    assert stats["figure_count"] == 1
    assert stats["table_count"] == 1
    assert stats["warning_count"] == 1

    seams = payload["seams"]
    assert [seam["anchor_block_id"] for seam in seams] == ["b_para", "b_fig", "b_tail"]
    assert seams[0]["kind"] == "healed_split"
    assert seams[0]["is_risk"] is True
    assert seams[1]["kind"] == "exact_dedup"
    assert seams[1]["is_risk"] is True  # dropped_right_blocks > 0
    assert seams[2]["kind"] == "no_overlap"
    assert seams[2]["is_risk"] is False

    by_id = {block["block_id"]: block for block in payload["blocks"]}
    assert by_id["b_para"]["seam_indices"] == [0]
    assert by_id["b_para"]["risk_tags"] == ["healed_split"]
    assert by_id["b_fig"]["seam_indices"] == [1]
    # exact_dedup is a seam but not one of the frozen risk tag values.
    assert by_id["b_fig"]["risk_tags"] == ["figure_fallback"]
    assert by_id["b_tail"]["seam_indices"] == [2]
    assert by_id["b_empty"]["risk_tags"] == ["empty_provenance"]
    assert stats["risk_count"] == 4


def test_build_report_payload_orders_risk_tags_deterministically() -> None:
    doc = MergedDocument(
        job_id="job_risk",
        source_video="v.mp4",
        blocks=[
            DocumentBlock(
                block_id="b_risk",
                block_type=BlockType.FIGURE,
                text="caption",
                confidence=0.5,
                figure_asset_path="fig.png",
            )
        ],
    )
    payload = build_report_payload(doc)
    assert payload["blocks"][0]["risk_tags"] == [
        "low_confidence",
        "figure_fallback",
        "empty_provenance",
    ]


def test_build_report_payload_detects_anomalous_gaps() -> None:
    tmp = Path("/tmp/not-used")
    keyframes = [
        _keyframe(0, 0.0, tmp / "0.png"),
        _keyframe(1, 1.0, tmp / "1.png"),
        _keyframe(2, 2.0, tmp / "2.png"),
        _keyframe(3, 3.0, tmp / "3.png"),
        _keyframe(4, 60.0, tmp / "4.png"),
    ]
    payload = build_report_payload(_document(), keyframes=keyframes)
    frames = payload["keyframes"]
    assert [frame["gap_sec_from_prev"] for frame in frames] == [0.0, 1.0, 1.0, 1.0, 57.0]
    assert [frame["is_anomalous_gap"] for frame in frames] == [
        False,
        False,
        False,
        False,
        True,
    ]
    # kf_00000 is linked to b_head and b_para in document order.
    assert frames[0]["block_ids"] == ["b_head", "b_para"]
    assert frames[0]["timestamp_label"] == "00:00.0"


def test_build_report_payload_never_flags_with_too_few_gaps() -> None:
    tmp = Path("/tmp/not-used")
    keyframes = [_keyframe(0, 0.0, tmp / "0.png"), _keyframe(1, 30.0, tmp / "1.png")]
    payload = build_report_payload(_document(), keyframes=keyframes)
    assert [frame["is_anomalous_gap"] for frame in payload["keyframes"]] == [False, False]


# --------------------------------------------------------------- export


def test_export_inspection_report_writes_thumbs_and_figures(tmp_path: Path) -> None:
    doc = _document()
    keyframes = [
        _keyframe(0, 0.0, tmp_path / "keyframes" / "kf_00000.png"),
        _keyframe(1, 5.0, tmp_path / "keyframes" / "kf_00001.png"),
    ]
    for keyframe in keyframes:
        _write_image(Path(keyframe.image_path))
    assets = tmp_path / "assets"
    _write_image(assets / "fig.png", (40, 20))
    doc.blocks[3].figure_asset_path = str(assets / "fig.png")

    artifact = export_inspection_report(
        doc,
        tmp_path / "output",
        manifest=_manifest(tmp_path),
        keyframes=keyframes,
        stitch_decisions=_decisions(),
        source_assets_dir=assets,
    )

    assert artifact.path.is_file()
    assert artifact.size_bytes > 1024
    assert artifact.keyframe_count == 2
    assert artifact.block_count == 6
    assert artifact.seam_count == 3
    assert artifact.embedded_keyframes is False
    assert artifact.thumbs_dir == tmp_path / "output" / "report_thumbs"
    assert (artifact.thumbs_dir / "kf_00000.jpg").is_file()
    assert (tmp_path / "output" / "assets" / "fig.png").is_file()
    assert artifact.warnings == []

    html = artifact.path.read_text(encoding="utf-8")
    payload = _extract_payload(html)
    assert payload["keyframes"][0]["thumb_src"] == "report_thumbs/kf_00000.jpg"
    figure = next(block for block in payload["blocks"] if block["block_id"] == "b_fig")
    assert figure["figure_asset_src"] == "assets/fig.png"
    assert "innerHTML" not in html


def test_export_inspection_report_embeds_keyframes(tmp_path: Path) -> None:
    doc = _document()
    keyframes = [_keyframe(0, 0.0, tmp_path / "keyframes" / "kf_00000.png")]
    _write_image(Path(keyframes[0].image_path))
    assets = tmp_path / "assets"
    _write_image(assets / "fig.png", (40, 20))
    doc.blocks[3].figure_asset_path = str(assets / "fig.png")

    artifact = export_inspection_report(
        doc,
        tmp_path / "output",
        keyframes=keyframes,
        source_assets_dir=assets,
        embed_keyframes=True,
    )

    assert artifact.embedded_keyframes is True
    assert artifact.thumbs_dir is None
    assert not (tmp_path / "output" / "report_thumbs").exists()
    assert not (tmp_path / "output" / "assets").exists()
    html = artifact.path.read_text(encoding="utf-8")
    payload = _extract_payload(html)
    assert payload["keyframes"][0]["thumb_src"].startswith("data:image/jpeg;base64,")
    figure = next(block for block in payload["blocks"] if block["block_id"] == "b_fig")
    assert figure["figure_asset_src"].startswith("data:image/png;base64,")
    assert "report_thumbs/" not in html


def test_export_inspection_report_tolerates_missing_keyframes(tmp_path: Path) -> None:
    doc = _document()
    good = _keyframe(0, 0.0, tmp_path / "keyframes" / "kf_00000.png")
    _write_image(Path(good.image_path))
    missing = _keyframe(1, 5.0, tmp_path / "keyframes" / "kf_00001.png")
    corrupt = _keyframe(2, 9.0, tmp_path / "keyframes" / "kf_00002.png")
    (tmp_path / "keyframes").mkdir(parents=True, exist_ok=True)
    (tmp_path / "keyframes" / "kf_00002.png").write_bytes(b"not an image")

    artifact = export_inspection_report(
        doc,
        tmp_path / "output",
        keyframes=[good, missing, corrupt],
        stitch_decisions=[],
    )
    assert artifact.keyframe_count == 3
    assert artifact.warning_count == 4
    assert len(artifact.warnings) == 3
    payload = _extract_payload(artifact.path.read_text(encoding="utf-8"))
    srcs = [frame["thumb_src"] for frame in payload["keyframes"]]
    assert srcs[0] is not None
    assert srcs[1] is None
    assert srcs[2] is None


# --------------------------------------------------------------- mermaid

MERMAID_SNIPPET = "graph TD;\n  A[Start] --> B[Done];"


def test_export_inspection_report_bundles_mermaid_sidecar(tmp_path: Path) -> None:
    assets = tmp_path / "assets"
    _write_image(assets / "fig.png", (40, 20))
    doc = _document()
    doc.blocks[3].figure_asset_path = str(assets / "fig.png")
    doc.blocks[3].mermaid_code = MERMAID_SNIPPET

    artifact = export_inspection_report(
        doc, tmp_path / "output", source_assets_dir=assets
    )

    vendor = tmp_path / "output" / "report_vendor" / "mermaid.min.js"
    assert vendor.is_file()
    assert vendor.stat().st_size > 1024
    assert artifact.mermaid_script_path == vendor
    assert artifact.warnings == []

    html = artifact.path.read_text(encoding="utf-8")
    assert '<script src="report_vendor/mermaid.min.js"></script>' in html
    assert "<!--__MERMAID_SCRIPT_TAG__-->" not in html
    assert "innerHTML" not in html


def test_mermaid_runtime_containment_is_verified_before_any_copy() -> None:
    """P2-1: the destination must be verified before bytes are written."""
    import inspect

    import video_scribe.export.report as report_module

    source = inspect.getsource(report_module._prepare_mermaid_runtime)
    checked = source.index("is_relative_to")
    copied = source.index("shutil.copyfile")
    assert checked < copied
    # The rejection path bails out instead of falling through to the copy.
    assert "Rejected Mermaid runtime destination" in source


def test_export_inspection_report_skips_mermaid_without_diagram_codes(
    tmp_path: Path,
) -> None:
    artifact = export_inspection_report(_document(), tmp_path / "output")
    assert artifact.mermaid_script_path is None
    assert not (tmp_path / "output" / "report_vendor").exists()
    html = artifact.path.read_text(encoding="utf-8")
    assert "report_vendor/mermaid.min.js" not in html
    assert "<!--__MERMAID_SCRIPT_TAG__-->" not in html


def test_export_inspection_report_treats_blank_mermaid_as_absent(
    tmp_path: Path,
) -> None:
    doc = _document()
    doc.blocks[3].mermaid_code = "   \n "
    artifact = export_inspection_report(doc, tmp_path / "output")
    assert artifact.mermaid_script_path is None
    assert not (tmp_path / "output" / "report_vendor").exists()
    assert "report_vendor/mermaid.min.js" not in artifact.path.read_text("utf-8")


def test_export_inspection_report_can_disable_mermaid(tmp_path: Path) -> None:
    doc = _document()
    doc.blocks[3].mermaid_code = MERMAID_SNIPPET
    artifact = export_inspection_report(
        doc, tmp_path / "output", render_mermaid=False
    )
    assert artifact.mermaid_script_path is None
    assert not (tmp_path / "output" / "report_vendor").exists()
    html = artifact.path.read_text(encoding="utf-8")
    assert "report_vendor/mermaid.min.js" not in html
    assert "<!--__MERMAID_SCRIPT_TAG__-->" not in html


def test_export_inspection_report_keeps_mermaid_as_sidecar_when_embedded(
    tmp_path: Path,
) -> None:
    doc = _document()
    doc.blocks[3].mermaid_code = MERMAID_SNIPPET

    artifact = export_inspection_report(
        doc, tmp_path / "output", embed_keyframes=True
    )

    vendor = tmp_path / "output" / "report_vendor" / "mermaid.min.js"
    assert vendor.is_file()
    assert artifact.mermaid_script_path == vendor
    html = artifact.path.read_text(encoding="utf-8")
    assert '<script src="report_vendor/mermaid.min.js"></script>' in html
    # The 3.5 MB runtime is never inlined into the HTML payload.
    assert len(html) < 1_000_000


# --------------------------------------------------------------- locale


def test_export_inspection_report_default_locale_is_zh(tmp_path: Path) -> None:
    artifact = export_inspection_report(_document(), tmp_path / "output")
    html = artifact.path.read_text(encoding="utf-8")
    assert '<html lang="zh-CN">' in html
    assert _extract_payload(html)["locale"] == "zh"


def test_export_inspection_report_locale_en(tmp_path: Path) -> None:
    artifact = export_inspection_report(_document(), tmp_path / "output", locale="en")
    html = artifact.path.read_text(encoding="utf-8")
    assert '<html lang="en">' in html
    assert _extract_payload(html)["locale"] == "en"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("zh-CN", "zh"), ("zh_cn", "zh"), ("EN-us", "en"), (" en ", "en")],
)
def test_export_inspection_report_normalizes_locale(
    tmp_path: Path, raw: str, expected: str
) -> None:
    artifact = export_inspection_report(_document(), tmp_path / "output", locale=raw)
    assert _extract_payload(artifact.path.read_text(encoding="utf-8"))["locale"] == expected


def test_export_inspection_report_rejects_unknown_locale(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="supported locales"):
        export_inspection_report(_document(), tmp_path / "output", locale="fr")


# --------------------------------------------------------------- pipeline


def _seed_job(tmp_path: Path, *, stage: StageName = StageName.DONE) -> Path:
    work_dir = tmp_path / "job"
    store = JobStore(work_dir)
    store.save_manifest(_manifest(tmp_path, stage=stage))
    doc = _document()
    keyframes = [
        _keyframe(0, 0.0, work_dir / "keyframes" / "kf_00000.png"),
        _keyframe(1, 5.0, work_dir / "keyframes" / "kf_00001.png"),
    ]
    for keyframe in keyframes:
        _write_image(Path(keyframe.image_path))
    store.upsert_keyframes(keyframes)
    store.save_merged_document(doc)
    (work_dir / "stitch_decisions.json").write_text(
        json.dumps([decision.model_dump(mode="json") for decision in _decisions()]),
        encoding="utf-8",
    )
    return work_dir


def test_pipeline_generate_report(tmp_path: Path) -> None:
    work_dir = _seed_job(tmp_path)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path / "work")
    artifact = pipeline.generate_report(work_dir=work_dir)
    assert artifact.path == work_dir / "output" / "inspection_report.html"
    assert artifact.path.is_file()
    assert artifact.block_count == 6
    assert artifact.seam_count == 3
    assert artifact.keyframe_count == 2
    assert (work_dir / "output" / "report_thumbs" / "kf_00000.jpg").is_file()

    embedded = pipeline.generate_report(
        work_dir=work_dir,
        embed_keyframes=True,
        report_filename="embedded.html",
    )
    assert embedded.path.name == "embedded.html"
    assert embedded.embedded_keyframes is True
    assert embedded.thumbs_dir is None


def test_pipeline_generate_report_refuses_stale_stage(tmp_path: Path) -> None:
    work_dir = _seed_job(tmp_path, stage=StageName.RECOGNIZE)
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path / "work")
    with pytest.raises(PipelineError, match="stale"):
        pipeline.generate_report(work_dir=work_dir)


def test_pipeline_generate_report_requires_document(tmp_path: Path) -> None:
    work_dir = tmp_path / "empty_job"
    store = JobStore(work_dir)
    store.save_manifest(_manifest(tmp_path))
    pipeline = VideoScribePipeline(AppConfig(), work_root=tmp_path / "work")
    with pytest.raises(PipelineError, match="No merged document"):
        pipeline.generate_report(work_dir=work_dir)


# --------------------------------------------------------------- CLI


def test_cli_report_human_and_json(tmp_path: Path) -> None:
    work_dir = _seed_job(tmp_path)
    runner = CliRunner()

    human = runner.invoke(cli_app, ["report", "--work-dir", str(work_dir)])
    assert human.exit_code == 0, human.output
    assert "Inspection report" in human.output
    assert "Blocks" in human.output
    assert "Keyframes" in human.output

    as_json = runner.invoke(cli_app, ["report", "--work-dir", str(work_dir), "--json"])
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.stdout)
    assert payload["path"].endswith("inspection_report.html")
    assert payload["block_count"] == 6
    assert payload["seam_count"] == 3
    assert payload["keyframe_count"] == 2
    assert payload["embedded_keyframes"] is False
    assert payload["thumbs_dir"].replace("\\", "/").endswith("output/report_thumbs")


def test_cli_report_lang_option(tmp_path: Path) -> None:
    work_dir = _seed_job(tmp_path)
    runner = CliRunner()

    zh = runner.invoke(cli_app, ["report", "--work-dir", str(work_dir), "--json"])
    assert zh.exit_code == 0, zh.output
    zh_html = Path(json.loads(zh.stdout)["path"]).read_text(encoding="utf-8")
    assert '<html lang="zh-CN">' in zh_html
    assert _extract_payload(zh_html)["locale"] == "zh"

    en = runner.invoke(
        cli_app, ["report", "--work-dir", str(work_dir), "--lang", "en", "--json"]
    )
    assert en.exit_code == 0, en.output
    en_html = Path(json.loads(en.stdout)["path"]).read_text(encoding="utf-8")
    assert '<html lang="en">' in en_html
    assert _extract_payload(en_html)["locale"] == "en"

    short = runner.invoke(
        cli_app, ["report", "--work-dir", str(work_dir), "-l", "zh-cn", "--json"]
    )
    assert short.exit_code == 0, short.output
    assert _extract_payload(Path(json.loads(short.stdout)["path"]).read_text("utf-8"))[
        "locale"
    ] == "zh"

    invalid = runner.invoke(
        cli_app, ["report", "--work-dir", str(work_dir), "--lang", "fr"]
    )
    assert invalid.exit_code == 2
    assert invalid.stdout == ""
    assert "fr" in invalid.stderr
    assert "supported" in invalid.stderr.lower()


# --------------------------------------------------------------- revision notes


def test_template_supports_per_block_revision_notes(tmp_path: Path) -> None:
    artifact = export_inspection_report(_document(), tmp_path / "output")
    html = artifact.path.read_text(encoding="utf-8")

    # Localized note UI keys (zh + en) ship inside the runtime dictionaries.
    assert (
        'notePlaceholder: "输入修改意见（如：这里改成 xxx、此处漏了一行、Mermaid 缺少节点）…"'
        in html
    )
    assert (
        'notePlaceholder: "Add revision note (e.g. change X to Y, missing line, '
        'Mermaid node fix)…"' in html
    )
    assert 'note: "批注"' in html
    assert 'note: "Note"' in html
    assert 'noteClear: "清除"' in html
    assert 'noteClear: "Clear"' in html
    assert 'noteSaved: "已保存"' in html
    assert 'noteSaved: "Saved"' in html

    # Per-block note trigger and revision JSON v1.1 with actionable items.
    assert '"data-act": "note"' in html
    assert '"video-scribe-review/1.1"' in html
    assert "actionable_items" in html
    assert "window.__VIDEO_SCRIBE_EXPORT_REVIEW__ = buildReviewPayload;" in html
    assert (
        'exportToast: "已导出审阅 JSON（已核对 {v} · 问题 {f} · 批注 {n}）"' in html
    )
    assert (
        'exportToast: "Exported review JSON ({v} verified · {f} flagged · {n} noted)"'
        in html
    )

    # Still a DOM-only runtime.
    assert "innerHTML" not in html
    assert "eval" not in html

    # Round-2 red-team fixes: status-stable note commits, consistent
    # unreviewed-risk accounting, and pending-note flushing on re-render/export.
    assert 'const prevNote = String((current && current.n) || "");' in html
    assert 'if (!next.s && prevNote === "") next.s = "flagged";' in html
    assert "const unreviewedRiskIds = riskIds.filter((id) => !statusOf(id));" in html
    assert "risk_unreviewed: unreviewedRiskIds.length" in html
    assert "unreviewed_risk_block_ids: unreviewedRiskIds" in html
    assert "function flushPendingNotes()" in html
    assert "flushPendingNotes();" in html


def test_build_report_payload_includes_heading_numbering_without_duplication() -> None:
    doc = MergedDocument(
        job_id="num_job",
        title="Numbered Doc",
        source_video="demo.mp4",
        blocks=[
            DocumentBlock(
                block_id="h1",
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="8.1",
                text="功能与边界",
                order_index=0,
            ),
            DocumentBlock(
                block_id="h2",
                block_type=BlockType.HEADING,
                heading_level=3,
                heading_numbering="8.2.1",
                text="8.2.1 轮速状态",
                order_index=1,
            ),
            DocumentBlock(
                block_id="h3",
                block_type=BlockType.HEADING,
                heading_level=1,
                heading_numbering=None,
                text="无编号标题",
                order_index=2,
            ),
        ],
    )
    payload = build_report_payload(doc)
    texts = {entry["block_id"]: entry["text"] for entry in payload["blocks"]}
    assert texts["h1"] == "8.1 功能与边界"
    assert texts["h2"] == "8.2.1 轮速状态"
    assert texts["h3"] == "无编号标题"


