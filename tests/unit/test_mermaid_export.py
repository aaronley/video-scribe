"""Unit tests for Phase 5 offline Mermaid export (no real browser launches)."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from docx import Document as DocxDocument
from docx.shared import Inches
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app as cli_app
from video_scribe.config import ExportConfig
from video_scribe.export import export_document
from video_scribe.export.docx import _needs_dedicated_pandoc_input, _write_pandoc_input, export_docx
from video_scribe.export.markdown import export_markdown, render_markdown, sync_assets
from video_scribe.export.mermaid_render import (
    MermaidRenderItem,
    MermaidRenderOutput,
    collect_mermaid_items,
    find_headless_browser,
    materialize_mermaid_assets,
    render_mermaid_batch,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DiagramMode,
    DocumentBlock,
    FigureType,
    MergedDocument,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions, ExportResult

MERMAID_CODE = "flowchart TD\n  A[采集] --> B[导出]"
SVG_TEXT = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50" '
    'width="100" height="50"><style>text{fill:#333}</style>'
    '<rect x="0" y="0" width="100" height="50" fill="#ffffff"/>'
    '<text x="10" y="25">A</text></svg>'
)


def _png_bytes(size: tuple[int, int] = (64, 48)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (255, 255, 255)).save(buffer, format="PNG", dpi=(240, 240))
    return buffer.getvalue()


PNG_BYTES = _png_bytes()


def _make_doc(
    tmp_path: Path,
    *,
    blocks: list[DocumentBlock] | None = None,
) -> MergedDocument:
    if blocks is None:
        blocks = [
            DocumentBlock(
                block_id="b1",
                block_type=BlockType.FIGURE,
                text="架构图",
                figure_type=FigureType.FLOWCHART,
                figure_asset_path="assets/fig_001.png",
                mermaid_code=MERMAID_CODE,
            )
        ]
    document = MergedDocument(
        job_id="job_mermaid",
        title="Mermaid Doc",
        source_video=str(tmp_path / "video.mp4"),
        blocks=blocks,
    )
    return document


def _seed_crop(tmp_path: Path, name: str = "fig_001.png", size=(120, 80)) -> Path:
    assets = tmp_path / "source_assets"
    assets.mkdir(parents=True, exist_ok=True)
    target = assets / name
    Image.new("RGB", size, (10, 90, 200)).save(target)
    return assets


def _sync_crop(output: Path, assets: Path) -> None:
    sync_assets(assets, output)


class _RecordingRenderer:
    def __init__(self, *, ok: bool = True) -> None:
        self.calls: list[list[MermaidRenderItem]] = []
        self.ok = ok

    def __call__(self, items):  # noqa: ANN001
        batch = list(items)
        self.calls.append(batch)
        if not self.ok:
            return {
                item.block_index: MermaidRenderOutput(
                    block_index=item.block_index,
                    ok=False,
                    error="synthetic render failure",
                )
                for item in batch
            }
        return {
            item.block_index: MermaidRenderOutput(
                block_index=item.block_index,
                ok=True,
                png_bytes=PNG_BYTES,
                svg_text=SVG_TEXT,
                width=64,
                height=48,
            )
            for item in batch
        }


# --------------------------------------------------------------------- markdown matrix


@pytest.mark.parametrize(
    ("mode", "replace_crop", "expect_svg", "expect_crop", "expect_source"),
    [
        (DiagramMode.MERMAID, False, True, False, False),
        (DiagramMode.HYBRID, False, True, True, False),
        (DiagramMode.HYBRID, True, True, False, False),
        (DiagramMode.CROP, False, False, True, False),
    ],
)
def test_render_markdown_mermaid_image_matrix(
    mode: DiagramMode,
    replace_crop: bool,
    expect_svg: bool,
    expect_crop: bool,
    expect_source: bool,
) -> None:
    document = _make_doc(Path("."))
    text, _warnings = render_markdown(
        document,
        ExportOptions(diagram_mode=mode),
        asset_names={"fig_001.png": "assets/fig_001.png"},
        mermaid_image_map={0: "assets/fig_001_mermaid.svg"},
        replace_crop_with_mermaid_image=replace_crop,
    )
    assert ("assets/fig_001_mermaid.svg" in text) is expect_svg
    assert ("assets/fig_001.png" in text) is expect_crop
    assert ("```mermaid" in text) is expect_source


def test_render_markdown_without_map_is_backward_compatible() -> None:
    document = _make_doc(Path("."))
    text, warnings = render_markdown(
        document,
        ExportOptions(diagram_mode=DiagramMode.HYBRID),
        asset_names={"fig_001.png": "assets/fig_001.png"},
    )
    assert "```mermaid\nflowchart TD" in text
    assert "](assets/fig_001.png)" in text
    assert warnings == []


def test_export_markdown_standalone_renders_svg_only(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    renderer = _RecordingRenderer()
    output = tmp_path / "out"
    artifact = export_markdown(
        document,
        output,
        ExportConfig(export_mermaid_svg=True),
        source_assets_dir=assets,
        mermaid_renderer=renderer,
    )
    assert len(renderer.calls) == 1
    svg_path = output / "assets" / "fig_001_mermaid.svg"
    assert svg_path.is_file()
    assert not (output / "assets" / "fig_001_mermaid.png").exists()
    text = (output / "mermaid-doc.md").read_text(encoding="utf-8")
    assert "![架构图](assets/fig_001_mermaid.svg)" in text
    assert "```mermaid" not in text
    assert artifact.assets_count == 2


def test_export_markdown_standalone_skips_render_when_svg_disabled(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    renderer = _RecordingRenderer()
    export_markdown(
        document,
        tmp_path / "out",
        ExportOptions(),
        mermaid_renderer=renderer,
    )
    assert renderer.calls == []


# --------------------------------------------------------------------- orchestration


def test_export_document_single_sync_and_single_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import video_scribe.export as export_pkg
    import video_scribe.export.markdown as markdown_module

    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    renderer = _RecordingRenderer()
    sync_calls: list[object] = []
    original_sync = markdown_module.sync_assets

    def counting_sync(source, output):  # noqa: ANN001
        sync_calls.append(source)
        return original_sync(source, output)

    monkeypatch.setattr(markdown_module, "sync_assets", counting_sync)
    monkeypatch.setattr(export_pkg, "sync_assets", counting_sync)

    result = export_document(
        document,
        tmp_path / "out",
        ExportConfig(
            formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX],
            prefer_pandoc=False,
            export_mermaid_svg=True,
            render_mermaid_for_docx=True,
        ),
        source_assets_dir=assets,
        mermaid_renderer=renderer,
    )
    assert len(sync_calls) == 1
    assert len(renderer.calls) == 1
    assert len(result.artifacts) == 2
    assert (tmp_path / "out" / "assets" / "fig_001_mermaid.png").is_file()
    assert (tmp_path / "out" / "assets" / "fig_001_mermaid.svg").is_file()
    for artifact in result.artifacts:
        assert artifact.assets_count == 3


def test_export_document_crop_mode_never_calls_renderer(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    renderer = _RecordingRenderer()
    export_document(
        document,
        tmp_path / "out",
        ExportConfig(
            formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX],
            prefer_pandoc=False,
            diagram_mode=DiagramMode.CROP,
            export_mermaid_svg=True,
        ),
        source_assets_dir=assets,
        mermaid_renderer=renderer,
    )
    assert renderer.calls == []


def test_duplicate_unnumbered_figures_keyed_by_block_index(tmp_path: Path) -> None:
    blocks = [
        DocumentBlock(
            block_id="",
            block_type=BlockType.FIGURE,
            text="图一",
            figure_type=FigureType.FLOWCHART,
            figure_asset_path="assets/dup.png",
            mermaid_code=MERMAID_CODE,
        ),
        DocumentBlock(
            block_id="",
            block_type=BlockType.FIGURE,
            text="图二",
            figure_type=FigureType.FLOWCHART,
            figure_asset_path="assets/dup.png",
            mermaid_code=MERMAID_CODE + "\n  B --> C",
        ),
    ]
    document = _make_doc(tmp_path, blocks=blocks)
    items = collect_mermaid_items(document)
    assert [item.block_index for item in items] == [0, 1]
    assert [item.filename_stem for item in items] == ["dup", "dup_2"]

    renderer = _RecordingRenderer()
    png_map, _svg_map = materialize_mermaid_assets(
        document,
        tmp_path / "out",
        write_png=True,
        write_svg=False,
        renderer=renderer,
    )
    assert set(png_map) == {0, 1}
    assert png_map[0] != png_map[1]
    assert (tmp_path / "out" / png_map[0]).is_file()
    assert (tmp_path / "out" / png_map[1]).is_file()


# --------------------------------------------------------------------- docx matrix


def _docx_paragraphs(path: Path) -> list[str]:
    rendered = DocxDocument(str(path))
    return [paragraph.text for paragraph in rendered.paragraphs if paragraph.text]


def test_docx_hybrid_render_failure_with_crop_embeds_crop(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    renderer = _RecordingRenderer(ok=False)
    artifact = export_docx(
        document,
        tmp_path / "out",
        ExportConfig(prefer_pandoc=False),
        source_assets_dir=assets,
        mermaid_renderer=renderer,
    )
    assert artifact.engine == "python-docx"
    paragraphs = _docx_paragraphs(Path(artifact.path))
    assert not any("flowchart" in text for text in paragraphs)
    assert any("架构图" in text for text in paragraphs)
    assert DocxDocument(artifact.path).inline_shapes


def test_docx_hybrid_render_failure_without_crop_keeps_source(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    renderer = _RecordingRenderer(ok=False)
    artifact = export_docx(
        document,
        tmp_path / "out",
        ExportConfig(prefer_pandoc=False),
        mermaid_renderer=renderer,
    )
    paragraphs = _docx_paragraphs(Path(artifact.path))
    assert any("flowchart TD" in text for text in paragraphs)
    assert any("Mermaid source" in text for text in paragraphs)


def test_docx_hybrid_render_disabled_keeps_legacy_source_and_crop(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    renderer = _RecordingRenderer()
    artifact = export_docx(
        document,
        tmp_path / "out",
        ExportConfig(prefer_pandoc=False),
        source_assets_dir=assets,
        render_mermaid=False,
        mermaid_renderer=renderer,
    )
    assert renderer.calls == []
    paragraphs = _docx_paragraphs(Path(artifact.path))
    assert any("flowchart TD" in text for text in paragraphs)
    assert DocxDocument(artifact.path).inline_shapes


def test_pandoc_input_replaces_mermaid_with_png(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    output = tmp_path / "out"
    output.mkdir()
    renderer = _RecordingRenderer()
    png_map, _ = materialize_mermaid_assets(
        document, output, write_png=True, write_svg=False, renderer=renderer
    )
    warnings: list[str] = []
    path = _write_pandoc_input(
        document,
        ExportOptions(diagram_mode=DiagramMode.HYBRID),
        output,
        warnings,
        mermaid_png_map=png_map,
        render_mermaid=True,
    )
    text = path.read_text(encoding="utf-8")
    assert "```mermaid" not in text
    assert "fig_001_mermaid.png" in text
    assert ".svg" not in text


def test_pandoc_anti_svg_leak_even_when_markdown_path_has_svg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    output = tmp_path / "out"
    output.mkdir()
    markdown_path = output / "mermaid-doc.md"
    markdown_path.write_text(
        "# Doc\n\n![架构图](assets/fig_001_mermaid.svg)\n", encoding="utf-8"
    )
    captured: dict[str, str] = {}

    def fake_run_pandoc(pandoc, markdown_input, target, out, options, warnings):  # noqa: ANN001
        captured["text"] = Path(markdown_input).read_text(encoding="utf-8")
        return False

    monkeypatch.setattr("video_scribe.export.docx._run_pandoc", fake_run_pandoc)
    export_docx(
        document,
        output,
        ExportConfig(
            prefer_pandoc=True,
            export_mermaid_svg=True,
            render_mermaid_for_docx=False,
        ),
        markdown_path=markdown_path,
        source_assets_dir=assets,
        render_mermaid=False,
    )
    assert ".svg" not in captured["text"]
    assert "fig_001.png" in captured["text"]


def test_needs_dedicated_pandoc_input_rules(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    assert _needs_dedicated_pandoc_input(
        document,
        ExportOptions(diagram_mode=DiagramMode.HYBRID),
        effective_export_svg=False,
        effective_render_mermaid=True,
        mermaid_png_map={},
    )
    # P0 regression: rendering disabled must NOT allow reusing an SVG-bearing
    # Markdown source while the document still carries valid Mermaid figures.
    assert _needs_dedicated_pandoc_input(
        document,
        ExportOptions(diagram_mode=DiagramMode.HYBRID),
        effective_export_svg=False,
        effective_render_mermaid=False,
        mermaid_png_map={},
    )
    assert not _needs_dedicated_pandoc_input(
        document,
        ExportOptions(diagram_mode=DiagramMode.CROP),
        effective_export_svg=False,
        effective_render_mermaid=True,
        mermaid_png_map={},
    )
    assert _needs_dedicated_pandoc_input(
        document,
        ExportOptions(diagram_mode=DiagramMode.CROP),
        effective_export_svg=True,
        effective_render_mermaid=False,
        mermaid_png_map={3: "assets/x.png"},
    )

    no_mermaid = _make_doc(
        tmp_path,
        blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text="plain")],
    )
    assert not _needs_dedicated_pandoc_input(
        no_mermaid,
        ExportOptions(diagram_mode=DiagramMode.HYBRID),
        effective_export_svg=False,
        effective_render_mermaid=False,
        mermaid_png_map={},
    )


def test_p0_export_document_never_leaks_svg_with_render_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    output = tmp_path / "out"
    captured: dict[str, str] = {}

    def fake_run_pandoc(pandoc, markdown_input, target, out, options, warnings):  # noqa: ANN001
        captured["text"] = Path(markdown_input).read_text(encoding="utf-8")
        return False

    monkeypatch.setattr("video_scribe.export.docx._run_pandoc", fake_run_pandoc)
    renderer = _RecordingRenderer()
    result = export_document(
        document,
        output,
        ExportOptions(
            formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX],
            diagram_mode=DiagramMode.HYBRID,
        ),
        source_assets_dir=assets,
        render_mermaid=False,
        render_mermaid_svg=True,
        mermaid_renderer=renderer,
    )
    assert len(renderer.calls) == 1
    markdown = (output / "mermaid-doc.md").read_text(encoding="utf-8")
    assert "fig_001_mermaid.svg" in markdown
    assert ".svg" not in captured["text"]
    assert "fig_001.png" in captured["text"]
    assert any(".docx" in artifact.path for artifact in result.artifacts)


def test_p0_standalone_export_docx_never_leaks_svg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    output = tmp_path / "out"
    output.mkdir()
    markdown_path = output / "mermaid-doc.md"
    markdown_path.write_text(
        "# Doc\n\n![架构图](assets/fig_001_mermaid.svg)\n", encoding="utf-8"
    )
    captured: dict[str, str] = {}

    def fake_run_pandoc(pandoc, markdown_input, target, out, options, warnings):  # noqa: ANN001
        captured["text"] = Path(markdown_input).read_text(encoding="utf-8")
        return False

    monkeypatch.setattr("video_scribe.export.docx._run_pandoc", fake_run_pandoc)
    export_docx(
        document,
        output,
        ExportOptions(prefer_pandoc=True, diagram_mode=DiagramMode.HYBRID),
        markdown_path=markdown_path,
        source_assets_dir=assets,
        render_mermaid=False,
    )
    assert ".svg" not in captured["text"]
    assert "fig_001.png" in captured["text"]


# --------------------------------------------------------------------- MERMAID mode fallback


def test_pandoc_mermaid_disabled_uses_crop_with_warning(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    output = tmp_path / "out"
    output.mkdir()
    _sync_crop(output, assets)
    warnings: list[str] = []
    path = _write_pandoc_input(
        document,
        ExportOptions(diagram_mode=DiagramMode.MERMAID),
        output,
        warnings,
        mermaid_png_map={},
        render_mermaid=False,
    )
    text = path.read_text(encoding="utf-8")
    assert "```mermaid" not in text
    assert "fig_001.png" in text
    assert any("unavailable or disabled" in warning for warning in warnings)


def test_pandoc_mermaid_disabled_without_crop_keeps_source_with_warning(
    tmp_path: Path,
) -> None:
    document = _make_doc(
        tmp_path,
        blocks=[
            DocumentBlock(
                block_id="b1",
                block_type=BlockType.FIGURE,
                text="架构图",
                figure_type=FigureType.FLOWCHART,
                mermaid_code=MERMAID_CODE,
            )
        ],
    )
    output = tmp_path / "out"
    output.mkdir()
    warnings: list[str] = []
    path = _write_pandoc_input(
        document,
        ExportOptions(diagram_mode=DiagramMode.MERMAID),
        output,
        warnings,
        mermaid_png_map={},
        render_mermaid=False,
    )
    text = path.read_text(encoding="utf-8")
    assert "```mermaid" in text
    assert any("unavailable or disabled" in warning for warning in warnings)


def test_docx_mermaid_disabled_uses_crop_with_warning(tmp_path: Path) -> None:
    document = _make_doc(tmp_path)
    assets = _seed_crop(tmp_path)
    renderer = _RecordingRenderer()
    artifact = export_docx(
        document,
        tmp_path / "out",
        ExportConfig(prefer_pandoc=False, diagram_mode=DiagramMode.MERMAID),
        source_assets_dir=assets,
        render_mermaid=False,
        mermaid_renderer=renderer,
    )
    assert renderer.calls == []
    assert any("unavailable or disabled" in warning for warning in artifact.warnings)
    paragraphs = _docx_paragraphs(Path(artifact.path))
    assert not any("flowchart" in text for text in paragraphs)
    assert DocxDocument(artifact.path).inline_shapes


def test_docx_mermaid_disabled_without_crop_keeps_source_with_warning(
    tmp_path: Path,
) -> None:
    document = _make_doc(
        tmp_path,
        blocks=[
            DocumentBlock(
                block_id="b1",
                block_type=BlockType.FIGURE,
                text="架构图",
                figure_type=FigureType.FLOWCHART,
                mermaid_code=MERMAID_CODE,
            )
        ],
    )
    artifact = export_docx(
        document,
        tmp_path / "out",
        ExportConfig(prefer_pandoc=False, diagram_mode=DiagramMode.MERMAID),
        render_mermaid=False,
    )
    assert any("unavailable or disabled" in warning for warning in artifact.warnings)
    paragraphs = _docx_paragraphs(Path(artifact.path))
    assert any("flowchart TD" in text for text in paragraphs)
    assert any("Mermaid source" in text for text in paragraphs)


def test_python_docx_clamps_tall_image_preserving_aspect(tmp_path: Path) -> None:
    document = _make_doc(
        tmp_path,
        blocks=[
            DocumentBlock(
                block_id="tall",
                block_type=BlockType.FIGURE,
                text="纵向流程图",
                figure_type=FigureType.FLOWCHART,
                figure_asset_path="assets/tall.png",
            )
        ],
    )
    assets = _seed_crop(tmp_path, name="tall.png", size=(100, 2000))
    artifact = export_docx(
        document,
        tmp_path / "out",
        ExportConfig(prefer_pandoc=False, diagram_mode=DiagramMode.CROP),
        source_assets_dir=assets,
    )
    shape = DocxDocument(artifact.path).inline_shapes[0]
    assert shape.height <= Inches(7.5)
    assert shape.width <= Inches(6.0)
    assert shape.height == pytest.approx(Inches(7.5), rel=1e-2)
    assert shape.width / shape.height == pytest.approx(100 / 2000, rel=1e-2)


# --------------------------------------------------------------------- browser discovery


def test_missing_video_scribe_browser_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "does-not-exist" / "msedge.exe"
    monkeypatch.setenv("VIDEO_SCRIBE_BROWSER", str(missing))
    browser, diagnostic = find_headless_browser()
    assert browser is None
    assert diagnostic is not None and "VIDEO_SCRIBE_BROWSER" in diagnostic
    assert str(missing) in diagnostic

    results = render_mermaid_batch(
        [MermaidRenderItem(0, "b1", MERMAID_CODE, "fig_001")]
    )
    assert results[0].ok is False
    assert results[0].error is not None and "VIDEO_SCRIBE_BROWSER" in results[0].error


def test_empty_batch_never_touches_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode():  # pragma: no cover - must not be called
        raise AssertionError("find_headless_browser must not run for an empty batch")

    monkeypatch.setattr(
        "video_scribe.export.mermaid_render.find_headless_browser", explode
    )
    assert render_mermaid_batch([]) == {}


# --------------------------------------------------------------------- CLI tri-state


def _fake_export_result() -> ExportResult:
    return ExportResult(output_dir=".", artifacts=[], provenance_path=None)


def test_cli_export_preserves_yaml_render_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from video_scribe.pipeline import VideoScribePipeline

    config_path = tmp_path / "export.yaml"
    config_path.write_text(
        'export:\n'
        '  formats: ["md"]\n'
        '  render_mermaid_for_docx: false\n'
        '  export_mermaid_svg: false\n',
        encoding="utf-8",
    )
    captured: dict[str, ExportOptions] = {}

    def fake_re_export(self, job_id=None, *, work_dir=None, output_dir=None, options=None):  # noqa: ANN001
        captured["options"] = options
        return _fake_export_result()

    monkeypatch.setattr(VideoScribePipeline, "re_export", fake_re_export)
    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["export", "--config", str(config_path), "--work-dir", str(tmp_path)]
    )
    assert result.exit_code == 0, result.stdout
    assert captured["options"].render_mermaid_for_docx is False
    assert captured["options"].export_mermaid_svg is False

    result = runner.invoke(
        cli_app,
        [
            "export",
            "--config",
            str(config_path),
            "--work-dir",
            str(tmp_path),
            "--render-mermaid",
            "--mermaid-svg",
        ],
    )
    assert result.exit_code == 0, result.stdout
    assert captured["options"].render_mermaid_for_docx is True
    assert captured["options"].export_mermaid_svg is True

    result = runner.invoke(
        cli_app,
        [
            "export",
            "--config",
            str(config_path),
            "--work-dir",
            str(tmp_path),
            "--no-render-mermaid",
            "--no-mermaid-svg",
        ],
    )
    assert result.exit_code == 0, result.stdout
    assert captured["options"].render_mermaid_for_docx is False
    assert captured["options"].export_mermaid_svg is False


@pytest.mark.parametrize(
    "flag",
    ["--render-mermaid", "--no-render-mermaid", "--mermaid-svg", "--no-mermaid-svg"],
)
def test_cli_revise_plan_only_rejects_mermaid_flags(tmp_path: Path, flag: str) -> None:
    review = tmp_path / "review.json"
    review.write_text("{}", encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["revise", "--plan-only", "--review", str(review), flag],
    )
    assert result.exit_code == 2, result.stdout
