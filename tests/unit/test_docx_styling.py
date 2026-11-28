"""Unit tests for Phase 5.1 Word Markdown-style code cards, code pills and callouts."""

from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import pytest
from docx import Document as DocxDocument
from lxml import etree
from PIL import Image

from video_scribe.export.docx import (
    _PPR_ORDER,
    _RPR_ORDER,
    _apply_markdown_docx_styles,
    export_docx,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
)
from video_scribe.schemas.export import ExportOptions

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
W = f"{{{W_NS}}}"
M = f"{{{M_NS}}}"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
W14_NS = "http://schemas.microsoft.com/office/word/2010/wordml"

CODE_FILL = "F6F8FA"
CODE_BORDER = "D0D7DE"
CODE_ACCENT = "4F6BED"
INLINE_FILL = "EFF2F5"
CALLOUT_FILL = "F8FAFC"
CALLOUT_ACCENT = "94A3B8"

PANDOC = shutil.which("pandoc")
requires_pandoc = pytest.mark.skipif(PANDOC is None, reason="pandoc not installed")

DOC_HEADER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<w:document xmlns:w="{W_NS}" xmlns:m="{M_NS}" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    f'xmlns:mc="{MC_NS}" xmlns:w14="{W14_NS}" mc:Ignorable="w14">\n'
)
STYLES_HEADER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<w:styles xmlns:w="{W_NS}" xmlns:mc="{MC_NS}" xmlns:w14="{W14_NS}" '
    'mc:Ignorable="w14">\n'
)


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (16, 12), (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


PNG_BYTES = _png_bytes()
FOOTNOTES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<w:footnotes xmlns:w="{W_NS}"><w:footnote w:id="1"><w:p><w:r>'
    '<w:t>脚注内容</w:t></w:r></w:p></w:footnote></w:footnotes>'
).encode()
CONTENT_TYPES_XML = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-'
    b'package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
    b'<Default Extension="png" ContentType="image/png"/>'
    b'<Override PartName="/word/document.xml" ContentType="application/vnd.'
    b'openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    b'<Override PartName="/word/styles.xml" ContentType="application/vnd.'
    b'openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>'
)
RELS_XML = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
    b'2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'
)

STYLES_XML = (
    STYLES_HEADER
    + '<w:style w:type="paragraph" w:customStyle="1" w:styleId="SourceCode">'
    '<w:name w:val="Source Code"/><w:basedOn w:val="Normal"/>'
    '<w:link w:val="VerbatimChar"/><w:pPr><w:wordWrap w:val="off"/></w:pPr></w:style>\n'
    '<w:style w:customStyle="1" w:styleId="VerbatimChar" w:type="character">'
    '<w:name w:val="Verbatim Char"/><w:basedOn w:val="BodyTextChar"/>'
    '<w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/><w:sz w:val="22"/></w:rPr>'
    "</w:style>\n"
    '<w:style w:styleId="BlockText" w:type="paragraph"><w:name w:val="Block Text"/>'
    '<w:basedOn w:val="BodyText"/><w:next w:val="BodyText"/>'
    '<w:uiPriority w:val="9"/><w:unhideWhenUsed/><w:qFormat/>'
    '<w:pPr><w:spacing w:after="100" w:before="100"/>'
    '<w:ind w:firstLine="0" w:left="480" w:right="480"/></w:pPr></w:style>\n'
    '<w:style w:type="character" w:customStyle="1" w:styleId="KeywordTok">'
    '<w:name w:val="KeywordTok"/><w:basedOn w:val="VerbatimChar"/>'
    '<w:rPr><w:b/><w:color w:val="007020"/></w:rPr></w:style>\n'
    "</w:styles>"
).encode("utf-8")

DOCUMENT_XML = (
    DOC_HEADER
    + """
<w:body>
  <w:p><w:pPr><w:pStyle w:val="BodyText"/></w:pPr>
    <w:r><w:t xml:space="preserve">Some </w:t></w:r>
    <w:r><w:rPr><w:rStyle w:val="VerbatimChar"/></w:rPr><w:t>inline_code</w:t></w:r>
    <w:r><w:t xml:space="preserve"> text.</w:t></w:r>
  </w:p>
  <w:p><w:pPr><w:pStyle w:val="SourceCode"/></w:pPr>
    <w:r><w:rPr><w:rStyle w:val="KeywordTok"/></w:rPr><w:t>def</w:t></w:r>
    <w:r><w:rPr><w:rStyle w:val="NormalTok"/></w:rPr><w:t xml:space="preserve"> x:</w:t></w:r>
  </w:p>
  <w:p><w:pPr><w:pStyle w:val="BlockText"/></w:pPr>
    <w:r><w:t>注意：这是一个提示框。</w:t></w:r>
  </w:p>
  <w:p><w:pPr><w:pStyle w:val="FirstParagraph"/></w:pPr>
    <w:r><w:t>Math: </w:t></w:r>
    <m:oMath><m:r><m:t>a</m:t></m:r></m:oMath>
  </w:p>
  <w:p><w:r><w:drawing><wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">
    <a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" r:embed="rId9"/>
  </wp:inline></w:drawing></w:r></w:p>
</w:body>
</w:document>
"""
).encode("utf-8")


def _write_synthetic_pandoc_docx(path: Path) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        archive.writestr("_rels/.rels", RELS_XML)
        archive.writestr("word/document.xml", DOCUMENT_XML)
        archive.writestr("word/styles.xml", STYLES_XML)
        archive.writestr("word/footnotes.xml", FOOTNOTES_XML)
        archive.writestr("word/media/image1.png", PNG_BYTES)
    return path


def _parts(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {info.filename: archive.read(info.filename) for info in archive.infolist()}


def _xml(path: Path, part: str) -> etree._Element:
    return etree.fromstring(_parts(path)[part])


def _style(root: etree._Element, style_id: str) -> etree._Element:
    for style in root.iter(f"{W}style"):
        if style.get(f"{W}styleId") == style_id:
            return style
    raise AssertionError(f"missing style {style_id}")


def _child(parent: etree._Element, name: str) -> etree._Element | None:
    return parent.find(f"{W}{name}")


def _assert_valid_order(container: etree._Element, order: tuple[str, ...]) -> None:
    indexes = [
        order.index(child.tag.rsplit("}", 1)[-1])
        for child in container
        if isinstance(child.tag, str) and child.tag.rsplit("}", 1)[-1] in order
    ]
    assert indexes == sorted(indexes), (
        f"OOXML child order violated: {[c.tag.rsplit('}', 1)[-1] for c in container]}"
    )


def _make_document() -> MergedDocument:
    return MergedDocument(
        job_id="job_styling",
        title="样式导出",
        source_video="video.mp4",
        blocks=[
            DocumentBlock(block_type=BlockType.HEADING, text="样式导出", heading_level=1),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="正文包含 `inline_code` 片段。",
            ),
            DocumentBlock(
                block_type=BlockType.CODE,
                text="def f(x):\n    return x  # 中文注释",
                code_language="python",
            ),
            DocumentBlock(block_type=BlockType.CALLOUT, text="注意这里的提示。"),
        ],
    )


def _code_paragraph(root: etree._Element) -> etree._Element:
    for paragraph in root.iter(f"{W}p"):
        properties = _child(paragraph, "pPr")
        if properties is None:
            continue
        shading = _child(properties, "shd")
        if shading is not None and shading.get(f"{W}fill") == CODE_FILL:
            return paragraph
    raise AssertionError("no code card paragraph")


def _styled_paragraph(root: etree._Element, style_id: str) -> etree._Element:
    for paragraph in root.iter(f"{W}p"):
        p_style = paragraph.find(f"{W}pPr/{W}pStyle")
        if p_style is not None and p_style.get(f"{W}val") == style_id:
            return paragraph
    raise AssertionError(f"no paragraph with style {style_id}")


def _callout_paragraph(root: etree._Element) -> etree._Element:
    for paragraph in root.iter(f"{W}p"):
        properties = _child(paragraph, "pPr")
        if properties is None:
            continue
        shading = _child(properties, "shd")
        if shading is not None and shading.get(f"{W}fill") == CALLOUT_FILL:
            return paragraph
    raise AssertionError("no callout paragraph")


def test_python_docx_fallback_code_card_and_callout(tmp_path: Path) -> None:
    artifact = export_docx(
        _make_document(),
        tmp_path,
        ExportOptions(prefer_pandoc=False),
        sync_source_assets=False,
    )
    assert artifact.engine == "python-docx"

    root = _xml(Path(artifact.path), "word/document.xml")

    code = _code_paragraph(root)
    properties = _child(code, "pPr")
    assert properties is not None
    shading = _child(properties, "shd")
    assert shading is not None
    assert shading.get(f"{W}val") == "clear"
    assert shading.get(f"{W}color") == "auto"

    borders = _child(properties, "pBdr")
    assert borders is not None
    left = _child(borders, "left")
    assert left is not None
    assert (left.get(f"{W}color"), left.get(f"{W}sz"), left.get(f"{W}space")) == (
        CODE_ACCENT,
        "18",
        "8",
    )
    for side in ("top", "right", "bottom"):
        border = _child(borders, side)
        assert border is not None
        assert border.get(f"{W}val") == "single"
        assert border.get(f"{W}color") == CODE_BORDER
        assert border.get(f"{W}sz") == "4"
        assert border.get(f"{W}space") == "6"

    spacing = _child(properties, "spacing")
    assert spacing is not None
    assert (spacing.get(f"{W}before"), spacing.get(f"{W}after")) == ("120", "140")
    assert (spacing.get(f"{W}line"), spacing.get(f"{W}lineRule")) == ("264", "auto")
    indent = _child(properties, "ind")
    assert indent is not None
    assert (indent.get(f"{W}left"), indent.get(f"{W}right")) == ("120", "120")

    run = next(iter(code.findall(f"{W}r")))
    run_properties = _child(run, "rPr")
    assert run_properties is not None
    fonts = _child(run_properties, "rFonts")
    assert fonts is not None
    for attribute in ("ascii", "hAnsi", "cs"):
        assert fonts.get(f"{W}{attribute}") == "Consolas"
    assert fonts.get(f"{W}eastAsia") == "Microsoft YaHei"
    assert _child(run_properties, "sz").get(f"{W}val") == "19"
    assert _child(run_properties, "szCs").get(f"{W}val") == "19"

    callout = _callout_paragraph(root)
    callout_properties = _child(callout, "pPr")
    assert callout_properties is not None
    callout_borders = _child(callout_properties, "pBdr")
    assert callout_borders is not None
    callout_left = _child(callout_borders, "left")
    assert callout_left is not None
    assert callout_left.get(f"{W}color") == CALLOUT_ACCENT
    assert callout_left.get(f"{W}sz") == "18"
    assert callout_left.get(f"{W}space") == "8"
    callout_spacing = _child(callout_properties, "spacing")
    assert (callout_spacing.get(f"{W}before"), callout_spacing.get(f"{W}after")) == (
        "100",
        "120",
    )
    callout_indent = _child(callout_properties, "ind")
    assert (callout_indent.get(f"{W}left"), callout_indent.get(f"{W}right")) == (
        "240",
        "120",
    )

    for paragraph in root.iter(f"{W}p"):
        ppr = _child(paragraph, "pPr")
        if ppr is not None:
            _assert_valid_order(ppr, _PPR_ORDER)


def test_apply_markdown_docx_styles_synthetic_pandoc(tmp_path: Path) -> None:
    path = _write_synthetic_pandoc_docx(tmp_path / "pandoc.docx")
    before = _parts(path)
    _apply_markdown_docx_styles(path)
    after = _parts(path)

    # Untouched parts survive byte-for-byte (media, footnotes, rels, types).
    for name, data in before.items():
        if name not in {"word/document.xml", "word/styles.xml"}:
            assert after[name] == data, f"{name} was modified"

    styles = _xml(path, "word/styles.xml")

    source = _style(styles, "SourceCode")
    assert source.find(f"{W}pPr/{W}wordWrap") is None, "wordWrap must be removed"
    source_ppr = source.find(f"{W}pPr")
    assert _child(source_ppr, "shd").get(f"{W}fill") == CODE_FILL
    source_left = source_ppr.find(f"{W}pBdr/{W}left")
    assert source_left.get(f"{W}color") == CODE_ACCENT
    assert source_left.get(f"{W}sz") == "18"
    for side in ("top", "right", "bottom"):
        border = source_ppr.find(f"{W}pBdr/{W}{side}")
        assert border.get(f"{W}color") == CODE_BORDER
        assert border.get(f"{W}sz") == "4"
        assert border.get(f"{W}space") == "6"
    source_fonts = source.find(f"{W}rPr/{W}rFonts")
    assert source_fonts.get(f"{W}ascii") == "Consolas"
    assert source_fonts.get(f"{W}hAnsi") == "Consolas"
    assert source_fonts.get(f"{W}cs") == "Consolas"
    assert source_fonts.get(f"{W}eastAsia") == "Microsoft YaHei"
    assert source.find(f"{W}rPr/{W}sz").get(f"{W}val") == "19"
    assert source.find(f"{W}rPr/{W}szCs").get(f"{W}val") == "19"
    assert source.find(f"{W}rPr/{W}color") is None
    _assert_valid_order(source_ppr, _PPR_ORDER)
    _assert_valid_order(source.find(f"{W}rPr"), _RPR_ORDER)

    verbatim = _style(styles, "VerbatimChar")
    assert verbatim.find(f"{W}rPr/{W}shd") is None, "style-level pill shading is forbidden"
    verbatim_fonts = verbatim.find(f"{W}rPr/{W}rFonts")
    assert verbatim_fonts.get(f"{W}ascii") == "Consolas"
    assert verbatim_fonts.get(f"{W}hAnsi") == "Consolas"
    assert verbatim_fonts.get(f"{W}cs") == "Consolas"
    assert verbatim_fonts.get(f"{W}eastAsia") == "Microsoft YaHei"
    assert verbatim.find(f"{W}rPr/{W}sz").get(f"{W}val") == "20"
    assert verbatim.find(f"{W}rPr/{W}szCs").get(f"{W}val") == "20"
    _assert_valid_order(verbatim.find(f"{W}rPr"), _RPR_ORDER)

    block = _style(styles, "BlockText")
    block_ppr = block.find(f"{W}pPr")
    assert _child(block_ppr, "shd").get(f"{W}fill") == CALLOUT_FILL
    block_left = block_ppr.find(f"{W}pBdr/{W}left")
    assert block_left.get(f"{W}color") == CALLOUT_ACCENT
    assert block_left.get(f"{W}sz") == "18"
    assert block_left.get(f"{W}space") == "8"
    assert block_ppr.find(f"{W}spacing").get(f"{W}before") == "100"
    assert block_ppr.find(f"{W}spacing").get(f"{W}after") == "120"
    assert block_ppr.find(f"{W}ind").get(f"{W}left") == "240"
    assert block_ppr.find(f"{W}ind").get(f"{W}right") == "120"
    _assert_valid_order(block_ppr, _PPR_ORDER)

    document = _xml(path, "word/document.xml")
    paragraphs = list(document.iter(f"{W}p"))
    inline = next(p for p in paragraphs if p.find(f"{W}pPr/{W}pStyle") is not None
                  and p.find(f"{W}pPr/{W}pStyle").get(f"{W}val") == "BodyText")
    inline_run = inline.findall(f"{W}r")[1]
    inline_shading = inline_run.find(f"{W}rPr/{W}shd")
    assert inline_shading is not None
    assert inline_shading.get(f"{W}fill") == INLINE_FILL
    assert inline_shading.get(f"{W}val") == "clear"
    assert inline_shading.get(f"{W}color") == "auto"
    _assert_valid_order(inline_run.find(f"{W}rPr"), _RPR_ORDER)

    source_paragraph = next(
        p for p in paragraphs
        if p.find(f"{W}pPr/{W}pStyle") is not None
        and p.find(f"{W}pPr/{W}pStyle").get(f"{W}val") == "SourceCode"
    )
    for run in source_paragraph.findall(f"{W}r"):
        assert run.find(f"{W}rPr/{W}shd") is None, "SourceCode runs must not be double-shaded"

    # Namespaces, equations, and synthetic media remain intact.
    raw_styles = after["word/styles.xml"].decode("utf-8")
    raw_document = after["word/document.xml"].decode("utf-8")
    for prefix in ("w", "mc", "m"):
        assert f"xmlns:{prefix}=" in raw_document or f"xmlns:{prefix}=" in raw_styles
    assert 'mc:Ignorable="w14"' in raw_document
    assert 'xmlns:w14="' in raw_document
    assert document.find(f".//{M}oMath") is not None
    assert after["word/footnotes.xml"] == FOOTNOTES_XML
    assert after["word/media/image1.png"] == PNG_BYTES
    assert b"ns0:" not in after["word/document.xml"]
    assert b"ns0:" not in after["word/styles.xml"]


def test_apply_markdown_docx_styles_is_idempotent(tmp_path: Path) -> None:
    path = _write_synthetic_pandoc_docx(tmp_path / "pandoc.docx")
    _apply_markdown_docx_styles(path)
    first = _parts(path)
    _apply_markdown_docx_styles(path)
    second = _parts(path)
    assert first["word/styles.xml"] == second["word/styles.xml"]
    assert first["word/document.xml"] == second["word/document.xml"]


def test_apply_markdown_docx_styles_rejects_missing_parts(tmp_path: Path) -> None:
    path = tmp_path / "broken.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
    with pytest.raises(ValueError):
        _apply_markdown_docx_styles(path)


@requires_pandoc
def test_real_pandoc_export_gets_markdown_styling(tmp_path: Path) -> None:
    artifact = export_docx(
        _make_document(),
        tmp_path,
        ExportOptions(prefer_pandoc=True),
        sync_source_assets=False,
    )
    assert artifact.engine == "pandoc"

    path = Path(artifact.path)
    DocxDocument(str(path))  # the post-processed package still parses cleanly
    styles = _xml(path, "word/styles.xml")
    source = _style(styles, "SourceCode")
    assert source.find(f"{W}pPr/{W}wordWrap") is None
    assert source.find(f"{W}pPr/{W}shd").get(f"{W}fill") == CODE_FILL
    assert source.find(f"{W}pPr/{W}pBdr/{W}left").get(f"{W}color") == CODE_ACCENT
    assert _style(styles, "BlockText").find(f"{W}pPr/{W}shd").get(f"{W}fill") == CALLOUT_FILL

    document = _xml(path, "word/document.xml")
    assert _styled_paragraph(document, "SourceCode") is not None
    assert _styled_paragraph(document, "BlockText") is not None

    inline_runs = [
        run
        for paragraph in document.iter(f"{W}p")
        for run in paragraph.findall(f"{W}r")
        if run.find(f"{W}rPr/{W}rStyle") is not None
        and run.find(f"{W}rPr/{W}rStyle").get(f"{W}val") == "VerbatimChar"
    ]
    assert inline_runs, "pandoc inline code run missing"
    assert all(
        run.find(f"{W}rPr/{W}shd").get(f"{W}fill") == INLINE_FILL for run in inline_runs
    )


@requires_pandoc
def test_custom_reference_doc_skips_style_override(tmp_path: Path) -> None:
    reference = tmp_path / "reference.docx"
    DocxDocument().save(str(reference))

    artifact = export_docx(
        _make_document(),
        tmp_path / "out",
        ExportOptions(prefer_pandoc=True, docx_reference_path=str(reference)),
        sync_source_assets=False,
    )
    assert artifact.engine == "pandoc"

    styles_raw = _parts(Path(artifact.path))["word/styles.xml"].decode("utf-8")
    assert CODE_FILL not in styles_raw
    assert CALLOUT_FILL not in styles_raw
    assert CODE_ACCENT not in styles_raw
    assert CALLOUT_ACCENT not in styles_raw
