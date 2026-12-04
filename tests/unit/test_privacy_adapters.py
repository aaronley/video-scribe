"""Unit tests for Phase 15 Track 3B native document security adapters."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest
from docx import Document as DocxDocument
from pptx import Presentation

from video_scribe.config import PrivacyConfig
from video_scribe.privacy.adapters import (
    inspect_and_project_document,
    validate_zip_archive_safety,
)
from video_scribe.privacy.engine import PrivacyEngine
from video_scribe.privacy.models import PrivacyValidationError
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.schemas.document_ir import BlockType
from video_scribe.schemas.privacy import (
    MarkCategory,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    SourceClassification,
)

_DOCX_CONTENT_TYPES = b"""<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml"
ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""
_DOCX_ROOT_RELS = b"""<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1"
Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
Target="word/document.xml"/>
</Relationships>"""
_DOCX_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _policy(
    *,
    mode: PrivacyMode = PrivacyMode.STANDARD,
    require_authorization: bool = False,
) -> PrivacyPolicyEngine:
    config = PrivacyConfig(
        enabled=True,
        mode=mode,
        default_decision=PrivacyDecision.ALLOW,
        require_authorization=require_authorization,
    )
    return PrivacyPolicyEngine(config)


def _inspect(path: Path, *, policy: PrivacyPolicyEngine | None = None):
    return inspect_and_project_document(
        path,
        job_id="job_doc_001",
        source_id="src_doc_001",
        policy_engine=policy or _policy(),
        source_classification=SourceClassification.PUBLIC,
    )


def _make_pdf(path: Path, *, text: str = "Hello World", extra: str = "") -> None:
    content = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    header = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    body = bytearray(header)
    offsets: list[int] = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body.extend(f"{index} 0 obj\n".encode())
        body.extend(obj)
        body.extend(b"\nendobj\n")
    xref_offset = len(body)
    body.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        body.extend(f"{offset:010d} 00000 n \n".encode())
    body.extend(
        f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    if extra:
        body.extend(extra.encode())
    path.write_bytes(bytes(body))


def _make_encrypted_pdf(path: Path) -> None:
    _make_pdf(path)
    data = path.read_bytes().replace(
        b"trailer\n<< /Size 6 /Root 1 0 R >>",
        b"trailer\n<< /Size 6 /Root 1 0 R /Encrypt 6 0 R >>",
    )
    path.write_bytes(data)


def _make_docx(
    path: Path,
    *,
    body_xml: str | None = None,
    extra_entries: dict[str, bytes] | None = None,
    utf16: bool = False,
) -> None:
    body = body_xml or (
        f'<w:document xmlns:w="{_DOCX_W_NS}"><w:body>'
        "<w:p><w:r><w:t>Visible paragraph</w:t></w:r></w:p>"
        "</w:body></w:document>"
    )
    document_bytes = body.encode("utf-16" if utf16 else "utf-8")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _DOCX_CONTENT_TYPES)
        archive.writestr("_rels/.rels", _DOCX_ROOT_RELS)
        archive.writestr("word/document.xml", document_bytes)
        archive.writestr(
            "word/_rels/document.xml.rels",
            b'<?xml version="1.0" encoding="UTF-8"?><Relationships '
            b'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
        )
        for name, payload in (extra_entries or {}).items():
            archive.writestr(name, payload)


def _make_pptx(path: Path) -> None:
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Quarterly Review"
    textbox = slide.shapes.add_textbox(100000, 100000, 3000000, 500000)
    textbox.text_frame.text = "Visible body text"
    table_shape = slide.shapes.add_table(
        2, 2, 100000, 2000000, 3000000, 800000
    )
    table = table_shape.table
    table.cell(0, 0).text = "Name"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "Alpha"
    table.cell(1, 1).text = "42"
    presentation.save(path)


def _append_zip_entry(path: Path, name: str, payload: bytes) -> None:
    temporary = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(
        temporary, "w", zipfile.ZIP_DEFLATED
    ) as target:
        for info in source.infolist():
            target.writestr(info, source.read(info.filename))
        target.writestr(name, payload)
    temporary.replace(path)


def test_text_projection_heads_paragraphs_tables_code_and_equations(tmp_path: Path) -> None:
    source = tmp_path / "notes.md"
    source.write_text(
        "---\ntitle: Secret Title\nauthor: Alice\n---\n"
        "# Visible Heading\n\n"
        "A normal paragraph with an email alice@example.com.\n\n"
        "| Name | Value |\n| --- | --- |\n| Alpha | 42 |\n\n"
        "```python\nprint('hello')\n```\n\n"
        "$$\nx^2 + y^2 = z^2\n$$\n",
        encoding="utf-8",
    )
    result = _inspect(source)
    assert result.source_format == "text"
    assert result.decision == PrivacyDecision.ALLOW
    assert result.metadata_summary["text_frontmatter_key_count"] == "2"
    assert any(block.block_type == BlockType.HEADING for block in result.blocks)
    assert any(block.block_type == BlockType.TABLE for block in result.blocks)
    assert any(block.block_type == BlockType.CODE for block in result.blocks)
    assert any(block.block_type == BlockType.EQUATION for block in result.blocks)
    joined = "\n".join(block.text for block in result.blocks)
    assert "Secret Title" not in joined
    assert "Visible Heading" in joined


def test_text_hidden_comments_and_remote_links_are_excluded(tmp_path: Path) -> None:
    source = tmp_path / "notes.md"
    source.write_text(
        "<!-- hidden comment secret -->\n"
        "Visible text ![alt](https://example.com/pixel.png) and "
        "[link](https://example.com/page)\n"
        "[ref]: https://example.com/ref\n",
        encoding="utf-8",
    )
    result = _inspect(source)
    assert result.decision == PrivacyDecision.ALLOW
    assert "hidden comment secret" not in "\n".join(block.text for block in result.blocks)
    assert "example.com" not in "\n".join(block.text for block in result.blocks)
    assert "html_comment" in result.hidden_content_types
    assert any(finding.category == MarkCategory.CODE_ID for finding in result.findings)


@pytest.mark.parametrize(
    "payload",
    [
        b"%PDF-1.7\nnot really",
        b"PK\x03\x04not really",
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32,
        b"plain\x00binary",
    ],
)
def test_text_adapter_rejects_binary_payloads(tmp_path: Path, payload: bytes) -> None:
    source = tmp_path / "spoofed.txt"
    source.write_bytes(payload)
    result = _inspect(source)
    assert result.decision == PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert ReasonCode.UNSUPPORTED_FORMAT in result.reason_codes


def test_pdf_projection_and_metadata(tmp_path: Path) -> None:
    source = tmp_path / "document.pdf"
    _make_pdf(source)
    result = _inspect(source)
    assert result.source_format == "pdf"
    assert result.decision == PrivacyDecision.ALLOW
    assert "Hello World" in "\n".join(block.text for block in result.blocks)
    assert result.metadata_summary["pdf_page_count"] == "1"


def test_pdf_encrypted_is_blocked_before_text_extraction(tmp_path: Path) -> None:
    source = tmp_path / "encrypted.pdf"
    _make_encrypted_pdf(source)
    result = _inspect(source)
    assert result.decision == PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert any(finding.category == MarkCategory.PROTECTED for finding in result.findings)
    assert ReasonCode.PROTECTED_MARK in result.reason_codes


def test_pdf_active_content_and_incremental_markers_are_detected(tmp_path: Path) -> None:
    source = tmp_path / "active.pdf"
    _make_pdf(source, extra="\n% /JavaScript /OpenAction /EmbeddedFiles /URI /AA\n")
    result = _inspect(source)
    assert result.decision == PrivacyDecision.BLOCK
    assert "javascript" in result.hidden_content_types
    assert "embedded_files" in result.hidden_content_types
    assert "pdf_external_uri" in result.hidden_content_types


def test_pdf_white_text_is_excluded_from_projection(tmp_path: Path) -> None:
    source = tmp_path / "white.pdf"
    content = (
        b"BT /F1 12 Tf 72 700 Td (Visible Text) Tj ET\n"
        b"BT /F1 12 Tf 1 1 1 rg 72 650 Td (White Hidden Text) Tj ET"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    header = b"%PDF-1.4\n"
    body = bytearray(header)
    offsets: list[int] = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body.extend(f"{index} 0 obj\n".encode())
        body.extend(obj)
        body.extend(b"\nendobj\n")
    xref_offset = len(body)
    body.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        body.extend(f"{offset:010d} 00000 n \n".encode())
    body.extend(
        f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    source.write_bytes(bytes(body))
    result = _inspect(source)
    visible = "\n".join(block.text for block in result.blocks)
    assert "Visible Text" in visible
    assert "White Hidden Text" not in visible
    assert "pdf_hidden_text" in result.hidden_content_types


def test_pdf_missing_optional_dependency_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "document.pdf"
    _make_pdf(source)
    monkeypatch.setitem(sys.modules, "pypdf", None)
    result = _inspect(source)
    assert result.detector_unavailable is True
    assert result.decision == PrivacyDecision.REVIEW
    assert ReasonCode.DETECTOR_UNAVAILABLE in result.reason_codes


def test_docx_projects_visible_content_and_strips_hidden_runs(tmp_path: Path) -> None:
    source = tmp_path / "document.docx"
    body = (
        f'<w:document xmlns:w="{_DOCX_W_NS}"><w:body>'
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        "<w:r><w:t>Visible Heading</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Visible paragraph.</w:t></w:r>"
        "<w:r><w:rPr><w:vanish/></w:rPr><w:t>Vanished Secret</w:t></w:r></w:p>"
        "<w:p><w:del><w:r><w:delText>Deleted Secret</w:delText></w:r></w:del></w:p>"
        "<w:p><w:r><w:instrText>INCLUDEPICTURE \"https://example.com/x.png\""
        "</w:instrText></w:r></w:p>"
        "<w:p><w:fldSimple w:instr=\" HYPERLINK https://example.com \">"
        "<w:r><w:t>external link</w:t></w:r></w:fldSimple></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Name</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Value</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>Alpha</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>42</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "</w:body></w:document>"
    )
    _make_docx(source, body_xml=body)
    result = _inspect(source)
    assert result.source_format == "docx"
    assert result.decision == PrivacyDecision.ALLOW
    joined = "\n".join(block.text for block in result.blocks)
    assert "Visible Heading" in joined
    assert "Visible paragraph." in joined
    assert "Vanished Secret" not in joined
    assert "Deleted Secret" not in joined
    assert any(block.block_type == BlockType.TABLE for block in result.blocks)
    assert "hidden_run" in result.hidden_content_types
    assert "tracked_deletion" in result.hidden_content_types
    assert "external_field" in result.hidden_content_types
    assert "external_hyperlink" in result.hidden_content_types
    assert "external link" not in joined
    assert any(finding.category == MarkCategory.CODE_ID for finding in result.findings)


def test_docx_comments_headers_and_external_relationships_are_hidden(tmp_path: Path) -> None:
    source = tmp_path / "document.docx"
    extra = {
        "word/comments.xml": b"<comments>secret comment</comments>",
        "word/header1.xml": b"<header>secret header</header>",
        "word/_rels/header1.xml.rels": (
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" Target="https://example.com/x" '
            b'TargetMode="External"/></Relationships>'
        ),
    }
    _make_docx(source, extra_entries=extra)
    result = _inspect(source)
    assert "word_comments" in result.hidden_content_types
    assert "word_headers_footers" in result.hidden_content_types
    assert "docx_external_relationship" in result.hidden_content_types
    assert any(finding.category == MarkCategory.CODE_ID for finding in result.findings)


def test_docx_macro_is_protected_and_blocks(tmp_path: Path) -> None:
    source = tmp_path / "macro.docx"
    _make_docx(source, extra_entries={"word/vbaProject.bin": b"macro"})
    result = _inspect(source)
    assert result.decision == PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert any(finding.category == MarkCategory.PROTECTED for finding in result.findings)


def test_zip_bomb_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "bomb.docx"
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _DOCX_CONTENT_TYPES)
        archive.writestr("word/document.xml", b"<x/>")
        archive.writestr("word/bomb.bin", b"\x00" * (2 * 1024 * 1024))
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(source)


def test_zip_path_traversal_and_duplicates_are_rejected(tmp_path: Path) -> None:
    traversal = tmp_path / "traversal.zip"
    with zipfile.ZipFile(traversal, "w") as archive:
        archive.writestr("../escape.txt", b"x")
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(traversal)

    duplicate = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(duplicate, "w") as archive:
        archive.writestr("word/document.xml", b"<x/>")
        archive.writestr("word\\document.xml", b"<x/>")
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(duplicate)


def test_docx_utf16_xxe_is_rejected_before_parser_open(tmp_path: Path) -> None:
    source = tmp_path / "xxe.docx"
    xxe = (
        f'<!DOCTYPE root [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        f'<w:document xmlns:w="{_DOCX_W_NS}"><w:body><w:p><w:r>'
        "<w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>"
    )
    _make_docx(source, body_xml=xxe, utf16=True)
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(source)
    result = _inspect(source)
    assert result.decision == PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert ReasonCode.UNSUPPORTED_FORMAT in result.reason_codes


def test_pptx_projects_titles_text_and_tables(tmp_path: Path) -> None:
    source = tmp_path / "slides.pptx"
    _make_pptx(source)
    result = _inspect(source)
    assert result.source_format == "pptx"
    assert result.decision == PrivacyDecision.ALLOW
    joined = "\n".join(block.text for block in result.blocks)
    assert "Quarterly Review" in joined
    assert "Visible body text" in joined
    assert any(block.block_type == BlockType.HEADING for block in result.blocks)
    assert any(block.block_type == BlockType.TABLE for block in result.blocks)


def test_pptx_off_slide_shape_and_hidden_slide_are_excluded(tmp_path: Path) -> None:
    source = tmp_path / "slides.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    visible = slide.shapes.add_textbox(100000, 100000, 2000000, 400000)
    visible.text_frame.text = "Visible shape"
    off_slide = slide.shapes.add_textbox(-2000000, 100000, 1000000, 400000)
    off_slide.text_frame.text = "Off slide secret"
    hidden = presentation.slides.add_slide(presentation.slide_layouts[6])
    hidden_box = hidden.shapes.add_textbox(100000, 100000, 2000000, 400000)
    hidden_box.text_frame.text = "Hidden slide secret"
    hidden._element.set("show", "0")
    presentation.save(source)
    result = _inspect(source)
    joined = "\n".join(block.text for block in result.blocks)
    assert "Visible shape" in joined
    assert "Off slide secret" not in joined
    assert "Hidden slide secret" not in joined
    assert "pptx_off_slide_shape" in result.hidden_content_types
    assert "pptx_hidden_slide" in result.hidden_content_types


def test_pptx_external_relationship_is_code_id(tmp_path: Path) -> None:
    source = tmp_path / "external.pptx"
    _make_pptx(source)
    rels = (
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId9" Target="https://example.com/x" '
        b'TargetMode="External"/></Relationships>'
    )
    _append_zip_entry(source, "ppt/slides/_rels/slide9.xml.rels", rels)
    result = _inspect(source)
    assert "pptx_external_relationship" in result.hidden_content_types
    assert any(finding.category == MarkCategory.CODE_ID for finding in result.findings)


def test_pptx_macro_is_protected(tmp_path: Path) -> None:
    source = tmp_path / "macro.pptx"
    _make_pptx(source)
    _append_zip_entry(source, "ppt/vbaProject.bin", b"macro")
    result = _inspect(source)
    assert result.decision == PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert any(finding.category == MarkCategory.PROTECTED for finding in result.findings)


def test_pptx_missing_optional_dependency_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "slides.pptx"
    _make_pptx(source)
    monkeypatch.setitem(sys.modules, "pptx", None)
    result = _inspect(source)
    assert result.detector_unavailable is True
    assert ReasonCode.DETECTOR_UNAVAILABLE in result.reason_codes


def test_manager_engine_delegates_document_projection(tmp_path: Path) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("# Heading\n\nBody text.\n", encoding="utf-8")
    engine = PrivacyEngine(policy_engine=_policy())
    result = engine.inspect_and_project_document(
        source,
        job_id="job_doc_002",
        source_id="src_doc_002",
        source_classification=SourceClassification.PUBLIC,
    )
    assert result.source_format == "text"
    assert any(block.block_type == BlockType.HEADING for block in result.blocks)


def test_docx_generation_with_python_docx_round_trip(tmp_path: Path) -> None:
    source = tmp_path / "python_docx.docx"
    document = DocxDocument()
    document.add_heading("Generated Heading", level=1)
    document.add_paragraph("Generated paragraph.")
    document.save(source)
    result = _inspect(source)
    joined = "\n".join(block.text for block in result.blocks)
    assert "Generated Heading" in joined
    assert "Generated paragraph." in joined
