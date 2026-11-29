"""Unit and smoke tests for Phase 13 Track 1 (PDF, Obsidian, Notion exporters)."""

from __future__ import annotations

import io
import subprocess
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from video_scribe import __version__
from video_scribe.export import (
    export_document,
    export_notion,
    export_obsidian,
    export_pdf,
    pdf_engine_available,
    render_print_html,
)
from video_scribe.export.mermaid_render import MermaidRenderOutput
from video_scribe.schemas.document_ir import (
    BlockType,
    DiagramMode,
    DocumentBlock,
    FigureType,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions


def _png_bytes(color: tuple[int, int, int] = (24, 100, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="PNG")
    return buf.getvalue()


def _seed_asset(output_dir: Path, rel: str = "assets/fig_001.png") -> Path:
    target = output_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_png_bytes())
    return target


def _rich_doc(tmp_path: Path) -> MergedDocument:
    return MergedDocument(
        job_id="job_p13",
        title="Phase 13 综合测试文档",
        source_video=str(tmp_path / "lecture_demo.mp4"),
        blocks=[
            DocumentBlock(
                block_id="h1",
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="1.",
                text="架构概览",
                provenance=ProvenanceRef(frame_ids=["kf_001"], timestamp_start=1.5),
            ),
            DocumentBlock(
                block_id="p1",
                block_type=BlockType.PARAGRAPH,
                text="这是第一段正文，包含中文与 English 混排。",
            ),
            DocumentBlock(
                block_id="l1",
                block_type=BlockType.LIST,
                text="- 要点一\n- 要点二",
            ),
            DocumentBlock(
                block_id="t1",
                block_type=BlockType.TABLE,
                table_headers=["模块", "引擎"],
                table_rows=[["PDF", "chromium-pdf"], ["Notion", "notion-bundle"]],
            ),
            DocumentBlock(
                block_id="c1",
                block_type=BlockType.CODE,
                code_language="python",
                text="def greet(name: str) -> str:\n    return f'hi {name}'",
            ),
            DocumentBlock(
                block_id="e1",
                block_type=BlockType.EQUATION,
                equation_display=True,
                text="$$E = mc^2$$",
            ),
            DocumentBlock(
                block_id="f1",
                block_type=BlockType.FIGURE,
                figure_type=FigureType.FLOWCHART,
                text="系统流程图",
                figure_asset_path="assets/fig_001.png",
                mermaid_code="flowchart TD\n  A[输入] --> B[导出]",
            ),
            DocumentBlock(
                block_id="ca1",
                block_type=BlockType.CALLOUT,
                text="第一行提示\n第二行提示",
            ),
            DocumentBlock(
                block_id="fn1",
                block_type=BlockType.FOOTNOTE,
                text="参考来源注释",
            ),
        ],
    )


# --------------------------------------------------------------------- pdf_engine_available


def test_pdf_engine_available_handles_explicit_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = tmp_path / "msedge.exe"
    fake_exe.write_bytes(b"exe")
    assert pdf_engine_available(str(fake_exe)) == (True, None)
    assert pdf_engine_available(str(tmp_path / "missing.exe")) == (
        False,
        "cap.pdf.engine_missing",
    )
    assert pdf_engine_available("bad\x00path") == (False, "cap.pdf.engine_missing")

    monkeypatch.setattr(
        "video_scribe.export.pdf.find_headless_browser", lambda: (None, "not found")
    )
    assert pdf_engine_available() == (False, "cap.pdf.engine_missing")

    def boom() -> tuple[Path | None, str | None]:
        raise OSError("probe failed")

    monkeypatch.setattr("video_scribe.export.pdf.find_headless_browser", boom)
    assert pdf_engine_available() == (False, "cap.pdf.engine_missing")


# --------------------------------------------------------------------- render_print_html


def test_render_print_html_escapes_xss_and_stays_offline(tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()
    _seed_asset(output, "assets/fig_001.png")
    xss_payload = '<script>alert("xss")</script><img src=x onerror=alert(1)>'

    doc = MergedDocument(
        job_id="job_xss",
        title=f"Title {xss_payload}",
        source_video="demo.mp4",
        blocks=[
            DocumentBlock(
                block_id="h",
                block_type=BlockType.HEADING,
                heading_level=2,
                text=f"Heading {xss_payload}",
            ),
            DocumentBlock(
                block_id="p",
                block_type=BlockType.PARAGRAPH,
                text=f"Body {xss_payload}",
            ),
            DocumentBlock(
                block_id="t",
                block_type=BlockType.TABLE,
                table_headers=[xss_payload],
                table_rows=[[xss_payload]],
            ),
            DocumentBlock(
                block_id="c",
                block_type=BlockType.CODE,
                code_language='py"><script>',
                text=xss_payload,
            ),
            DocumentBlock(
                block_id="eq",
                block_type=BlockType.EQUATION,
                text=xss_payload,
            ),
            DocumentBlock(
                block_id="fig",
                block_type=BlockType.FIGURE,
                text=xss_payload,
                figure_asset_path="assets/fig_001.png",
            ),
            DocumentBlock(
                block_id="call",
                block_type=BlockType.CALLOUT,
                text=xss_payload,
            ),
            DocumentBlock(
                block_id="fn",
                block_type=BlockType.FOOTNOTE,
                text=xss_payload,
            ),
        ],
    )

    rendered = render_print_html(
        doc, output, ExportOptions(include_timestamps=True), include_toc=True
    )
    assert "<script>" not in rendered
    assert "<img src=x" not in rendered
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in rendered
    assert "&lt;img src=x onerror=alert(1)&gt;" in rendered
    assert "http://" not in rendered
    assert "https://" not in rendered
    assert "@page" in rendered
    assert "break-inside: avoid" in rendered
    assert "file://" in rendered
    assert "<nav class=\"toc\">" in rendered


def test_render_print_html_rejects_path_traversal_and_prefers_mermaid_png(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "secret.png"
    outside.write_bytes(_png_bytes((255, 0, 0)))

    output = tmp_path / "out"
    output.mkdir()
    crop_file = _seed_asset(output, "assets/fig_crop.png")
    mmd_file = _seed_asset(output, "assets/fig_001_mermaid.png")

    doc = MergedDocument(
        job_id="job_trav",
        title="Traversal Check",
        source_video="demo.mp4",
        blocks=[
            DocumentBlock(
                block_id="trav1",
                block_type=BlockType.FIGURE,
                text="Relative escape",
                figure_asset_path="../secret.png",
            ),
            DocumentBlock(
                block_id="trav2",
                block_type=BlockType.FIGURE,
                text="Absolute escape",
                figure_asset_path=str(outside),
            ),
            DocumentBlock(
                block_id="trav3",
                block_type=BlockType.FIGURE,
                text="URL escape",
                figure_asset_path="https://example.com/evil.png",
            ),
            DocumentBlock(
                block_id="ok_mmd",
                block_type=BlockType.FIGURE,
                text="Valid mermaid",
                figure_asset_path="assets/fig_crop.png",
                mermaid_code="flowchart TD\n  A --> B",
            ),
        ],
    )

    rendered = render_print_html(
        doc,
        output,
        ExportOptions(diagram_mode=DiagramMode.HYBRID),
        mermaid_png_map={3: "assets/fig_001_mermaid.png", 0: "../../secret.png"},
    )
    assert "secret.png" not in rendered
    assert "https://" not in rendered
    assert mmd_file.as_uri() in rendered
    assert crop_file.as_uri() not in rendered

    rendered_crop = render_print_html(
        doc,
        output,
        ExportOptions(diagram_mode=DiagramMode.CROP),
        mermaid_png_map={3: "assets/fig_001_mermaid.png"},
    )
    assert crop_file.as_uri() in rendered_crop


# --------------------------------------------------------------------- export_pdf


def test_export_pdf_mocked_browser_and_headless_new_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    _seed_asset(output, "assets/fig_001.png")
    doc = _rich_doc(tmp_path)
    fake_browser = tmp_path / "chrome.exe"
    fake_browser.write_bytes(b"bin")

    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):  # noqa: ANN001
        seen_cmds.append(list(cmd))
        pdf_arg = next(a for a in cmd if a.startswith("--print-to-pdf="))
        pdf_target = Path(pdf_arg.split("=", 1)[1])
        if "--headless" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "old headless failed")
        pdf_target.write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("video_scribe.export.pdf.subprocess.run", fake_run)
    artifact = export_pdf(
        doc,
        output,
        ExportOptions(),
        include_toc=True,
        browser_executable=str(fake_browser),
    )

    assert len(seen_cmds) == 2
    assert "--headless" in seen_cmds[0]
    assert "--headless=new" in seen_cmds[1]
    assert "--disable-gpu" in seen_cmds[1]
    assert "--no-pdf-header-footer" in seen_cmds[1]
    assert artifact.format == ExportFormat.PDF
    assert artifact.engine == "chromium-pdf"
    assert artifact.size_bytes > 0
    assert artifact.assets_count == 1
    pdf_path = Path(artifact.path)
    assert pdf_path.is_file()
    assert pdf_path.read_bytes().startswith(b"%PDF-")
    assert not list(output.glob(".vs_pdf_*"))


def test_export_pdf_rejects_corrupt_output_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    doc = _rich_doc(tmp_path)
    fake_browser = tmp_path / "chrome.exe"
    fake_browser.write_bytes(b"bin")

    def bad_run(cmd, **kwargs):  # noqa: ANN001
        pdf_arg = next(a for a in cmd if a.startswith("--print-to-pdf="))
        Path(pdf_arg.split("=", 1)[1]).write_bytes(b"NOT_A_PDF")
        return subprocess.CompletedProcess(cmd, 0, "", "Bearer super-secret-key")

    monkeypatch.setattr("video_scribe.export.pdf.subprocess.run", bad_run)
    with pytest.raises(RuntimeError) as exc_info:
        export_pdf(doc, output, ExportOptions(), browser_executable=str(fake_browser))

    assert "super-secret-key" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert not list(output.glob(".vs_pdf_*"))


def test_export_pdf_real_browser_smoke(tmp_path: Path) -> None:
    available, _code = pdf_engine_available()
    if not available:
        pytest.skip("No headless Edge/Chrome installed for real PDF smoke test")

    output = tmp_path / "out_real"
    output.mkdir()
    _seed_asset(output, "assets/fig_001.png")
    doc = _rich_doc(tmp_path)

    artifact = export_pdf(doc, output, ExportOptions(), include_toc=True)
    pdf_path = Path(artifact.path)
    assert pdf_path.is_file()
    assert artifact.size_bytes > 500
    assert pdf_path.read_bytes().startswith(b"%PDF-")
    assert not list(output.glob(".vs_pdf_*"))


# ------------------------------------------------------------------ export_obsidian & export_notion


def test_export_obsidian_bundle_and_deterministic_zip(tmp_path: Path) -> None:
    outside = tmp_path / "outside.png"
    outside.write_bytes(_png_bytes((200, 10, 10)))

    output = tmp_path / "out"
    output.mkdir()
    _seed_asset(output, "assets/fig_001.png")
    _seed_asset(output, "assets/unused_orphan.png")
    _seed_asset(output, "assets/fig_mmd.png")

    doc = _rich_doc(tmp_path)
    doc.blocks.append(
        DocumentBlock(
            block_id="trav_fig",
            block_type=BlockType.FIGURE,
            text="Blocked asset",
            figure_asset_path="../outside.png",
        )
    )

    art1 = export_obsidian(
        doc,
        output,
        ExportOptions(diagram_mode=DiagramMode.HYBRID),
        mermaid_png_map={6: "assets/fig_mmd.png"},
        include_toc=True,
    )
    zip1_bytes = Path(art1.path).read_bytes()

    art2 = export_obsidian(
        doc,
        output,
        ExportOptions(diagram_mode=DiagramMode.HYBRID),
        mermaid_png_map={6: "assets/fig_mmd.png"},
        include_toc=True,
    )
    zip2_bytes = Path(art2.path).read_bytes()

    assert art1.format == ExportFormat.OBSIDIAN
    assert art1.engine == "obsidian-bundle"
    assert art1.assets_count == 2
    assert zip1_bytes == zip2_bytes

    bundle_dir = output / "phase-13-综合测试文档_obsidian"
    md_text = (bundle_dir / "phase-13-综合测试文档.md").read_text(encoding="utf-8")
    assert md_text.startswith("---\n")
    assert "tags: [video-scribe]" in md_text
    assert f'video_scribe_version: "{__version__}"' in md_text
    assert "![[assets/fig_mmd.png]]" in md_text
    assert "![[assets/fig_001.png]]" in md_text
    assert "> [!note]\n> 第一行提示\n> 第二行提示" in md_text
    assert "$$\nE = mc^2\n$$" in md_text
    assert not (bundle_dir / "assets" / "unused_orphan.png").exists()
    assert not (bundle_dir / "assets" / "outside.png").exists()

    with zipfile.ZipFile(art1.path, "r") as zf:
        names = zf.namelist()
        assert names == sorted(names)
        assert "assets/fig_001.png" in names
        assert "assets/fig_mmd.png" in names
        assert "assets/unused_orphan.png" not in names
        assert "assets/outside.png" not in names


def test_export_notion_bundle_no_wikilinks_and_url_encoded_assets(
    tmp_path: Path,
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    _seed_asset(output, "assets/my diagram #1.png")
    _seed_asset(output, "assets/orphan.png")

    doc = MergedDocument(
        job_id="job_notion",
        title="Notion Export Test",
        source_video="demo.mp4",
        blocks=[
            DocumentBlock(
                block_id="f1",
                block_type=BlockType.FIGURE,
                text="Architecture Diagram",
                figure_asset_path="assets/my diagram #1.png",
            ),
            DocumentBlock(
                block_id="c1",
                block_type=BlockType.CALLOUT,
                text="Important detail\nSecond line",
            ),
            DocumentBlock(
                block_id="e1",
                block_type=BlockType.EQUATION,
                equation_display=True,
                text="a^2 + b^2 = c^2",
            ),
        ],
    )

    art1 = export_notion(
        doc, output, ExportOptions(diagram_mode=DiagramMode.CROP)
    )
    art2 = export_notion(
        doc, output, ExportOptions(diagram_mode=DiagramMode.CROP)
    )

    assert art1.format == ExportFormat.NOTION
    assert art1.engine == "notion-bundle"
    assert art1.assets_count == 1
    assert Path(art1.path).read_bytes() == Path(art2.path).read_bytes()

    bundle_dir = output / "notion-export-test_notion"
    md_text = (bundle_dir / "notion-export-test.md").read_text(encoding="utf-8")
    assert "![[" not in md_text
    assert "![Architecture Diagram](assets/my%20diagram%20%231.png)" in md_text
    assert "> **Note:** Important detail\n> Second line" in md_text
    assert "$$\na^2 + b^2 = c^2\n$$" in md_text

    with zipfile.ZipFile(art1.path, "r") as zf:
        names = zf.namelist()
        assert names == ["assets/my diagram #1.png", "notion-export-test.md"]


# ------------------------------------------------------------------ export_document orchestration


def test_export_document_ordering_shared_mermaid_and_error_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "out"
    assets_src = tmp_path / "src_assets"
    assets_src.mkdir()
    (assets_src / "fig_001.png").write_bytes(_png_bytes())

    doc = _rich_doc(tmp_path)
    png_bytes = _png_bytes((0, 128, 64))
    svg_text = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10" '
        'width="10" height="10"><rect width="10" height="10" fill="#fff"/></svg>'
    )
    render_calls: list[int] = []

    def fake_renderer(items):  # noqa: ANN001
        render_calls.append(len(items))
        return {
            item.block_index: MermaidRenderOutput(
                block_index=item.block_index,
                ok=True,
                png_bytes=png_bytes,
                svg_text=svg_text,
                width=64,
                height=48,
            )
            for item in items
        }

    def failing_pdf(*args, **kwargs):  # noqa: ANN001
        raise RuntimeError("PDF failed with Bearer tok-secret-999")

    monkeypatch.setattr("video_scribe.export.export_pdf", failing_pdf)

    options = ExportOptions(
        formats=[
            ExportFormat.JSON_IR,
            ExportFormat.NOTION,
            ExportFormat.PDF,
            ExportFormat.OBSIDIAN,
            ExportFormat.MARKDOWN,
        ],
        diagram_mode=DiagramMode.HYBRID,
    )

    with pytest.raises(RuntimeError, match="PDF failed"):
        export_document(
            doc,
            output,
            options,
            source_assets_dir=assets_src,
            mermaid_renderer=fake_renderer,
        )

    render_calls.clear()
    result = export_document(
        doc,
        output,
        options,
        source_assets_dir=assets_src,
        mermaid_renderer=fake_renderer,
        isolate_format_errors=True,
    )

    assert len(render_calls) == 1
    assert [a.format for a in result.artifacts] == [
        ExportFormat.MARKDOWN,
        ExportFormat.PDF,
        ExportFormat.OBSIDIAN,
        ExportFormat.NOTION,
        ExportFormat.JSON_IR,
    ]
    by_fmt = {a.format: a for a in result.artifacts}
    assert by_fmt[ExportFormat.MARKDOWN].engine == "native-markdown"
    assert Path(by_fmt[ExportFormat.MARKDOWN].path).is_file()
    assert by_fmt[ExportFormat.OBSIDIAN].engine == "obsidian-bundle"
    assert Path(by_fmt[ExportFormat.OBSIDIAN].path).is_file()
    assert by_fmt[ExportFormat.NOTION].engine == "notion-bundle"
    assert Path(by_fmt[ExportFormat.NOTION].path).is_file()
    assert by_fmt[ExportFormat.JSON_IR].engine == "native-json"
    assert Path(by_fmt[ExportFormat.JSON_IR].path).is_file()

    pdf_art = by_fmt[ExportFormat.PDF]
    assert pdf_art.path == ""
    assert pdf_art.size_bytes == 0
    assert pdf_art.engine == "failed"
    assert any("[REDACTED]" in w and "tok-secret-999" not in w for w in pdf_art.warnings)
