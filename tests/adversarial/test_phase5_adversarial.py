"""Adversarial Phase 5 tests: real offline rendering and hostile inputs."""

from __future__ import annotations

import base64
import io
import re
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from video_scribe.config import ExportConfig
from video_scribe.export.docx import export_docx
from video_scribe.export.mermaid_render import (
    MermaidRenderItem,
    MermaidRenderOutput,
    _validate_and_reencode_png,
    _validate_sanitized_svg,
    find_headless_browser,
    materialize_mermaid_assets,
    render_mermaid_batch,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    FigureType,
    MergedDocument,
)

BROWSER, BROWSER_DIAGNOSTIC = find_headless_browser()
requires_browser = pytest.mark.skipif(
    BROWSER is None, reason=f"no headless browser: {BROWSER_DIAGNOSTIC}"
)

FLOW_CODE = "flowchart LR\n  A[开始] --> B[处理]\n  B --> C[结束]"
SEQUENCE_CODE = (
    "sequenceDiagram\n"
    "  participant 用户\n"
    "  participant 服务端\n"
    "  用户->>服务端: 请求数据\n"
    "  服务端-->>用户: 返回结果"
)
MINDMAP_CODE = "mindmap\n  root((系统))\n    采集\n      帧\n    导出\n      文档"

_VALID_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
    '<rect x="0" y="0" width="10" height="10" fill="#ffffff"/></svg>'
)


def _png_bytes(size: tuple[int, int] = (32, 32)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (255, 255, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


def _docx_xml_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml").decode("utf-8", "replace")
    return re.sub(r"<[^>]+>", " ", xml)


def _docx_media(path: Path) -> dict[str, bytes]:
    media: dict[str, bytes] = {}
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if name.startswith("word/media/"):
                media[name] = archive.read(name)
    return media


def _viewbox(svg_text: str) -> tuple[float, float, float, float]:
    match = re.search(r'viewBox="([^"]+)"', svg_text)
    assert match is not None, svg_text[:200]
    parts = [float(value) for value in re.split(r"[\s,]+", match.group(1).strip())]
    assert len(parts) == 4
    return parts[0], parts[1], parts[2], parts[3]


def _background_rect(svg_text: str) -> tuple[float, float, float, float]:
    match = re.search(
        r'<rect x="([^"]+)" y="([^"]+)" width="([^"]+)" height="([^"]+)" '
        r'fill="#ffffff"',
        svg_text,
    )
    assert match is not None, "white background rect missing"
    return tuple(float(value) for value in match.groups())  # type: ignore[return-value]


@requires_browser
def test_real_batch_render_chinese_diagrams_with_negative_viewbox(tmp_path: Path) -> None:
    items = [
        MermaidRenderItem(0, "flow", FLOW_CODE, "flow"),
        MermaidRenderItem(1, "seq", SEQUENCE_CODE, "seq"),
        MermaidRenderItem(2, "mind", MINDMAP_CODE, "mind"),
    ]
    results = render_mermaid_batch(items)
    assert set(results) == {0, 1, 2}

    negatives = 0
    nonzero = 0
    for index, item in enumerate(items):
        output = results[index]
        assert output.ok is True, f"{item.filename_stem}: {output.error}"
        assert output.png_bytes and output.svg_text

        svg_text = output.svg_text
        lowered = svg_text.lower()
        assert "<script" not in lowered
        assert "<foreignobject" not in lowered
        validated, error = _validate_sanitized_svg(svg_text)
        assert error is None, error
        assert validated == svg_text

        min_x, min_y, width, height = _viewbox(svg_text)
        if min_x < 0 or min_y < 0:
            negatives += 1
        if min_x != 0 or min_y != 0:
            nonzero += 1
        rect = _background_rect(svg_text)
        assert rect == (min_x, min_y, float(-(-width // 1)), float(-(-height // 1)))

        with Image.open(io.BytesIO(output.png_bytes)) as image:
            assert image.format == "PNG"
            assert image.size == (output.width, output.height)
            dpi = image.info.get("dpi")
            assert dpi is not None
            assert dpi[0] == pytest.approx(240, rel=0.02)
            assert dpi[1] == pytest.approx(240, rel=0.02)
            rgb = image.convert("RGB")
            width_px, height_px = rgb.size
            for corner in (
                (0, 0),
                (width_px - 1, 0),
                (0, height_px - 1),
                (width_px - 1, height_px - 1),
            ):
                assert rgb.getpixel(corner) == (255, 255, 255)
            assert 1 <= width_px <= 4096
            assert 1 <= height_px <= 4096

    assert negatives >= 1, "expected a diagram with negative viewBox offsets"
    assert nonzero >= 1


@requires_browser
def test_hostile_init_directive_cannot_bypass_secure_lock() -> None:
    hostile = (
        '%%{init: {"htmlLabels": true, "securityLevel": "loose", '
        '"flowchart": {"htmlLabels": true}}}%%\n'
        "flowchart TD\n"
        "  A[<b>粗体</b>] --> B[结束]"
    )
    output = render_mermaid_batch([MermaidRenderItem(0, "evil", hostile, "evil")])[0]
    assert output.ok is True, output.error
    assert output.svg_text is not None
    lowered = output.svg_text.lower()
    assert "<foreignobject" not in lowered
    assert "<script" not in lowered
    assert "<b>" not in lowered
    validated, error = _validate_sanitized_svg(output.svg_text)
    assert error is None, error
    assert validated == output.svg_text


@pytest.mark.parametrize(
    "payload",
    [
        '<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<svg xmlns="http://www.w3.org/2000/svg">&xxe;</svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        "<foreignObject><div>label</div></foreignObject></svg>",
        '<svg xmlns="http://www.w3.org/2000/svg">'
        "<FOREIGNOBJECT><div>label</div></FOREIGNOBJECT></svg>",
        '<svg xmlns="http://www.w3.org/2000/svg"><Script>alert(1)</Script></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<Animate attributeName="href" to="javascript:alert(1)"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<rect width="10" height="10" ONLOAD="alert(1)"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<rect width="10" height="10" onload="alert(1)"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<rect width="10" height="10" onclick="steal()"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<a xlink:href="java\nscript:alert(1)"><text>x</text></a></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<a href=" vbscript:msgbox(1)"><text>x</text></a></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<use href="https://evil.example/sprite.svg#icon"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<style>@import url("https://evil.example/x.css");</style></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<rect width="10" height="10" style="fill:url(https://evil.example/g.svg#g)"/>'
        "</svg>",
        "<!ENTITY bomb 'xxxx'><svg xmlns=\"http://www.w3.org/2000/svg\"/>",
        "<svg",
        "",
    ],
)
def test_sanitized_svg_validation_rejects_hostile_payloads(payload: str) -> None:
    validated, error = _validate_sanitized_svg(payload)
    assert validated is None
    assert error


def test_sanitized_svg_validation_accepts_clean_markup() -> None:
    validated, error = _validate_sanitized_svg(_VALID_SVG)
    assert error is None
    assert validated == _VALID_SVG


def test_harness_tag_detection_is_case_insensitive() -> None:
    import inspect

    import video_scribe.export.mermaid_render as mermaid_render_module

    source = inspect.getsource(mermaid_render_module)
    # Case-sensitive DOM queries must not gate the dangerous-tag pre-checks.
    assert 'getElementsByTagName("foreignObject")' not in source
    assert 'getElementsByTagName("parsererror")' not in source
    assert "function hasTag(doc, tag)" in source
    assert 'hasTag(doc, "foreignobject")' in source
    assert 'hasTag(doc, "parsererror")' in source


def test_png_validation_rejects_corrupt_and_oversized_payloads() -> None:
    valid = _png_bytes((40, 30))
    assert _validate_and_reencode_png(None, max_dim=4096, dpi=240)[0] is None
    assert _validate_and_reencode_png("", max_dim=4096, dpi=240)[0] is None
    assert (
        _validate_and_reencode_png(
            base64.b64encode(b"not a png at all").decode(), max_dim=4096, dpi=240
        )[0]
        is None
    )
    assert (
        _validate_and_reencode_png(
            "!!!not-base64!!!", max_dim=4096, dpi=240
        )[0]
        is None
    )
    truncated = base64.b64encode(valid[:32]).decode()
    assert _validate_and_reencode_png(truncated, max_dim=4096, dpi=240)[0] is None
    jpeg_buffer = io.BytesIO()
    Image.new("RGB", (10, 10)).save(jpeg_buffer, format="JPEG")
    assert (
        _validate_and_reencode_png(
            base64.b64encode(jpeg_buffer.getvalue()).decode(), max_dim=4096, dpi=240
        )[0]
        is None
    )
    oversized = base64.b64encode(_png_bytes((128, 128))).decode()
    assert _validate_and_reencode_png(oversized, max_dim=64, dpi=240)[0] is None


def test_png_validation_reenvelopes_clean_png_with_240_dpi() -> None:
    clean, width, height, error = _validate_and_reencode_png(
        base64.b64encode(_png_bytes((40, 30))).decode(), max_dim=4096, dpi=240
    )
    assert error is None
    assert (width, height) == (40, 30)
    assert clean is not None
    with Image.open(io.BytesIO(clean)) as image:
        assert image.format == "PNG"
        dpi = image.info.get("dpi")
        assert dpi is not None
        assert dpi[0] == pytest.approx(240, rel=0.02)


def test_hostile_figure_asset_path_stays_inside_assets_dir(tmp_path: Path) -> None:
    document = MergedDocument(
        job_id="job_hostile",
        title="Hostile",
        source_video=str(tmp_path / "video.mp4"),
        blocks=[
            DocumentBlock(
                block_id="",
                block_type=BlockType.FIGURE,
                text="../../evil",
                figure_type=FigureType.FLOWCHART,
                figure_asset_path="../../evil.png",
                mermaid_code=FLOW_CODE,
            ),
            DocumentBlock(
                block_id="",
                block_type=BlockType.FIGURE,
                text="backslash",
                figure_type=FigureType.FLOWCHART,
                figure_asset_path="..\\..\\escape",
                mermaid_code=FLOW_CODE,
            ),
        ],
    )
    png = _png_bytes()
    svg = _VALID_SVG

    def renderer(items):  # noqa: ANN001
        return {
            item.block_index: MermaidRenderOutput(
                block_index=item.block_index,
                ok=True,
                png_bytes=png,
                svg_text=svg,
                width=32,
                height=32,
            )
            for item in items
        }

    warnings: list[str] = []
    output = tmp_path / "out"
    png_map, svg_map = materialize_mermaid_assets(
        document,
        output,
        write_png=True,
        write_svg=True,
        renderer=renderer,
        warnings=warnings,
    )
    assert set(png_map) == {0, 1}
    assets_dir = (output / "assets").resolve()
    written = sorted(path.name for path in assets_dir.iterdir() if path.is_file())
    assert written, warnings
    for name in written:
        assert (assets_dir / name).resolve().parent == assets_dir
    assert all(value.startswith("assets/") for value in png_map.values())
    assert all(value.startswith("assets/") for value in svg_map.values())
    assert not (tmp_path / "evil_mermaid.png").exists()
    assert not (tmp_path.parent / "evil_mermaid.png").exists()
    assert not (output / "escape_mermaid.png").exists()


def _make_docx_document(tmp_path: Path) -> tuple[MergedDocument, Path]:
    assets = tmp_path / "source_assets"
    assets.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 80), (30, 120, 200)).save(assets / "fig_001.png")
    document = MergedDocument(
        job_id="job_docx",
        title="图表导出",
        source_video=str(tmp_path / "video.mp4"),
        blocks=[
            DocumentBlock(block_type=BlockType.HEADING, text="图表导出", heading_level=1),
            DocumentBlock(
                block_id="b1",
                block_type=BlockType.FIGURE,
                text="架构图",
                figure_type=FigureType.FLOWCHART,
                figure_asset_path="assets/fig_001.png",
                mermaid_code=FLOW_CODE,
            ),
        ],
    )
    return document, assets


@requires_browser
@pytest.mark.parametrize("prefer_pandoc", [True, False])
def test_real_export_docx_embeds_rendered_png(
    tmp_path: Path, prefer_pandoc: bool
) -> None:
    document, assets = _make_docx_document(tmp_path)
    output = tmp_path / ("pandoc" if prefer_pandoc else "python_docx")
    artifact = export_docx(
        document,
        output,
        ExportConfig(
            prefer_pandoc=prefer_pandoc,
            render_mermaid_for_docx=True,
        ),
        source_assets_dir=assets,
    )
    if prefer_pandoc:
        assert artifact.engine == "pandoc"
    else:
        assert artifact.engine == "python-docx"

    rendered = output / "assets" / "fig_001_mermaid.png"
    assert rendered.is_file()
    rendered_bytes = rendered.read_bytes()

    media = _docx_media(Path(artifact.path))
    assert media, "docx contains no embedded media"
    assert any(data == rendered_bytes for data in media.values()), (
        "embedded media does not match the rendered Mermaid PNG"
    )

    text = _docx_xml_text(Path(artifact.path)).lower()
    assert "flowchart" not in text
    assert "mermaid source" not in text
    assert "架构图" in text
