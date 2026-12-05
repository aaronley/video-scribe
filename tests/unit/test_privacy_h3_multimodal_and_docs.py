"""H3 multimodal ASR, cross-page risk, and hardened document adapter tests."""

from __future__ import annotations

import hashlib
import os
import types
import zipfile
from pathlib import Path

from video_scribe.config import PrivacyConfig
from video_scribe.privacy.adapters.base import inspect_and_project_document
from video_scribe.privacy.cross_page_risk import analyze_cross_page_risk
from video_scribe.privacy.detectors import asr_local as asr_local_module
from video_scribe.privacy.detectors.asr_local import FasterWhisperLocalAsrBackend
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.subtitle_privacy import (
    AUDIO_REDACTION_LABEL,
    transcribe_and_sanitize_audio_local,
)
from video_scribe.schemas.document_ir import BlockType, DocumentBlock
from video_scribe.schemas.privacy import (
    DetectionEvidence,
    MarkCategory,
    ObservationStatus,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    ReasonCode,
    SourceClassification,
    SourceRef,
    SupportStatus,
)

_ARTIFACT_SHA = "a" * 64
_DOCX_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_DOCX_CT = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Default Extension="xml" ContentType="application/xml"/></Types>'
)


# --------------------------------------------------------------------------- helpers
def _policy() -> PrivacyPolicyEngine:
    return PrivacyPolicyEngine(
        PrivacyConfig(
            enabled=True,
            mode=PrivacyMode.STANDARD,
            default_decision=PrivacyDecision.ALLOW,
            require_authorization=False,
        )
    )


def _inspect(path: Path):
    return inspect_and_project_document(
        path,
        job_id="job_h3_001",
        source_id="src_h3_001",
        policy_engine=_policy(),
        source_classification=SourceClassification.PUBLIC,
    )


def _model_dir(root: Path) -> tuple[Path, dict[str, str]]:
    directory = root / "whisper-model"
    directory.mkdir()
    config = directory / "config.json"
    weights = directory / "model.bin"
    config.write_text("{}", encoding="utf-8")
    weights.write_bytes(b"weights-v1")
    hashes = {
        "config.json": hashlib.sha256(config.read_bytes()).hexdigest(),
        "model.bin": hashlib.sha256(weights.read_bytes()).hexdigest(),
    }
    return directory, hashes


class _FakeSegment:
    def __init__(self, text: str, start: float, end: float) -> None:
        self.text = text
        self.start = start
        self.end = end


_CAPTURED: dict[str, dict[str, object]] = {}


class _FakeModel:
    def __init__(self, model_path: str, **kwargs: object) -> None:
        _CAPTURED["init"] = {"model_path": model_path, **kwargs}

    def transcribe(self, audio_path: str, **kwargs: object):
        _CAPTURED["transcribe"] = {"audio_path": audio_path, **kwargs}
        return [_FakeSegment("Contact alice@example.com now", 0.0, 1.5)], object()


_FAKE_MODULE = types.SimpleNamespace(WhisperModel=_FakeModel)


def _finding(category: MarkCategory, page: int, *, reason: ReasonCode | None = None):
    return PrivacyFinding(
        finding_id=f"f_{category.value}_{page}",
        source=SourceRef(job_id="job_doc", source_id="src_doc", page_index=page),
        category=category,
        confidence=0.9,
        detector_id="test.detector",
        detector_version="1.0.0",
        policy_reason=reason,
    )


def _make_pdf(path: Path, extra: bytes = b"") -> None:
    content = b"BT /F1 12 Tf 72 700 Td (Hello World) Tj ET"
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
    body = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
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
    body.extend(extra)
    path.write_bytes(bytes(body))


def _make_docx_complex(path: Path) -> None:
    body = (
        f'<w:document xmlns:w="{_DOCX_W}"><w:body>'
        "<w:p><w:r><w:t>Visible paragraph</w:t></w:r></w:p>"
        '<w:ins w:id="1"><w:r><w:t>inserted</w:t></w:r></w:ins>'
        '<w:del w:id="2"><w:r><w:delText>deleted</w:delText></w:r></w:del>'
        "</w:body></w:document>"
    )
    rels = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
        b'officeDocument/2006/relationships/hyperlink" Target="https://example.com" '
        b'TargetMode="External"/></Relationships>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _DOCX_CT)
        archive.writestr("word/document.xml", body.encode("utf-8"))
        archive.writestr("word/_rels/document.xml.rels", rels)
        archive.writestr(
            "word/footnotes.xml",
            b'<?xml version="1.0"?><w:footnotes xmlns:w="'
            + _DOCX_W.encode()
            + b'"/>',
        )
        archive.writestr("word/embeddings/oleObject1.bin", b"OLE")

def _append_zip_entry(path: Path, name: str, payload: bytes) -> None:
    temporary = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(
        temporary, "w", zipfile.ZIP_DEFLATED
    ) as target:
        for info in source.infolist():
            target.writestr(info, source.read(info.filename))
        target.writestr(name, payload)
    temporary.replace(path)


# --------------------------------------------------------------------------- ASR
def test_asr_backend_is_unavailable_without_model_dir() -> None:
    backend = FasterWhisperLocalAsrBackend(model_dir=None)
    assert backend.is_available() is False
    assert backend.health_check()[0] is SupportStatus.UNAVAILABLE
    assert backend.capability.family == "audio"

    result = backend.transcribe_offline(
        "missing.wav",
        job_id="job_asr",
        source_id="src_asr",
        policy_fingerprint="fp",
    )
    assert result.support_status is SupportStatus.UNAVAILABLE
    assert result.cues == ()
    assert result.findings[0].policy_reason is ReasonCode.DETECTOR_UNAVAILABLE
    evidence = result.evidence[0]
    assert evidence.support_status is SupportStatus.UNAVAILABLE
    assert evidence.observation is ObservationStatus.INCONCLUSIVE
    assert ReasonCode.DETECTOR_UNAVAILABLE in evidence.reason_codes


def test_asr_backend_rejects_tampered_model_weights(tmp_path: Path) -> None:
    directory, hashes = _model_dir(tmp_path)
    (directory / "model.bin").write_bytes(b"tampered")
    backend = FasterWhisperLocalAsrBackend(
        model_dir=directory,
        expected_file_sha256s=hashes,
        whisper_module=_FAKE_MODULE,
    )
    assert backend.is_available() is False
    status, reason = backend.health_check()
    assert status is SupportStatus.UNAVAILABLE
    assert "SHA-256" in reason


def test_asr_backend_forces_local_only_and_is_deterministic(tmp_path: Path) -> None:
    directory, hashes = _model_dir(tmp_path)
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF....WAVE")
    backend = FasterWhisperLocalAsrBackend(
        model_dir=directory,
        expected_file_sha256s=hashes,
        whisper_module=_FAKE_MODULE,
    )
    assert backend.is_available() is True
    assert os.environ.get("HF_HUB_OFFLINE") == "1"

    result = backend.transcribe_offline(
        audio,
        job_id="job_asr",
        source_id="src_asr",
        policy_fingerprint="fp",
    )
    assert result.support_status is SupportStatus.SUPPORTED
    assert result.cues[0].text.startswith("Contact alice@example.com")
    assert _CAPTURED["init"]["local_files_only"] is True
    assert _CAPTURED["transcribe"]["vad_filter"] is True
    assert _CAPTURED["init"]["model_path"] == str(directory)
    assert result.model_digest is not None
    assert len(result.model_digest) == 64
    assert result.model_digest == backend.capability.model_digest

    second = FasterWhisperLocalAsrBackend(
        model_dir=directory,
        expected_file_sha256s=hashes,
        whisper_module=_FAKE_MODULE,
    )
    assert second.capability.model_digest == backend.capability.model_digest


def test_local_asr_sanitizes_pii_and_fails_closed(tmp_path: Path) -> None:
    directory, hashes = _model_dir(tmp_path)
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF....WAVE")
    backend = FasterWhisperLocalAsrBackend(
        model_dir=directory,
        expected_file_sha256s=hashes,
        whisper_module=_FAKE_MODULE,
    )
    config = PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        require_authorization=False,
    )
    wrapped = transcribe_and_sanitize_audio_local(
        audio,
        backend=backend,
        privacy_config=config,
        job_id="job_asr",
        source_id="src_asr",
        source_classification=SourceClassification.PUBLIC,
    )
    assert wrapped.result.decision is not PrivacyDecision.BLOCK
    assert wrapped.result.cues
    assert "alice@example.com" not in wrapped.result.cues[0].text
    assert AUDIO_REDACTION_LABEL in wrapped.result.cues[0].text
    assert isinstance(wrapped.evidence[0], DetectionEvidence)

    unavailable = FasterWhisperLocalAsrBackend(model_dir=None)
    failed = transcribe_and_sanitize_audio_local(
        audio,
        backend=unavailable,
        privacy_config=config,
        job_id="job_asr",
        source_id="src_asr",
        source_classification=SourceClassification.PUBLIC,
    )
    assert failed.result.decision is PrivacyDecision.BLOCK
    assert failed.result.cues == ()
    assert ReasonCode.DETECTOR_UNAVAILABLE in failed.result.reason_codes


def test_asr_checks_link_before_hashing_audio_file(
    tmp_path: Path, monkeypatch
) -> None:
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF....WAVE")
    hashed: list[Path] = []

    def fail_hash(path: Path) -> str:
        hashed.append(path)
        raise AssertionError("must not hash a link/reparse audio input")

    monkeypatch.setattr(asr_local_module, "_sha256_file", fail_hash)
    monkeypatch.setattr(asr_local_module, "is_link_or_reparse", lambda path: True)
    backend = FasterWhisperLocalAsrBackend(model_dir=None)
    result = backend.transcribe_offline(
        audio,
        job_id="job_asr",
        source_id="src_asr",
        policy_fingerprint="fp",
    )
    assert hashed == []
    assert result.support_status is SupportStatus.UNAVAILABLE
    assert "link" in result.reason



# ------------------------------------------------------------------- cross-page risk
def test_cross_page_split_credentials_and_email_are_detected() -> None:
    blocks = [
        DocumentBlock(block_type=BlockType.PARAGRAPH, text="prefix key=sk-ABCDEFGH"),
        DocumentBlock(block_type=BlockType.PARAGRAPH, text="IJKLMNOPQRST tail"),
        DocumentBlock(block_type=BlockType.PARAGRAPH, text="contact alice"),
        DocumentBlock(block_type=BlockType.PARAGRAPH, text="@example.com end"),
    ]
    report = analyze_cross_page_risk(
        blocks,
        (),
        policy_fingerprint="fp",
        artifact_sha256=_ARTIFACT_SHA,
    )
    categories = {finding.category for finding in report.split_findings}
    assert MarkCategory.CODE_ID in categories
    assert MarkCategory.TEXT_ENTITY in categories
    assert report.decision is PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in report.reason_codes
    assert report.evidence
    assert "ABCDEFGHIJKLMNOPQRST" not in str(report.metadata)


def test_cross_page_repeated_identity_header_flags_every_page() -> None:
    header = "ACME Confidential - alice@example.com"
    blocks = [
        DocumentBlock(
            block_type=BlockType.PARAGRAPH,
            text=f"{header}\nbody text {index}",
        )
        for index in range(3)
    ]
    report = analyze_cross_page_risk(
        blocks,
        (),
        policy_fingerprint="fp",
        artifact_sha256=_ARTIFACT_SHA,
    )
    pages = {
        finding.source.page_index
        for finding in report.findings
        if finding.category in {MarkCategory.VIS_REPEAT, MarkCategory.TEXT_ENTITY}
    }
    assert {0, 1, 2}.issubset(pages)
    assert report.repeated_headers
    assert all("alice@example.com" not in label for label in report.repeated_headers)
    assert report.decision in {PrivacyDecision.REVIEW, PrivacyDecision.LOCAL_ONLY}


def test_cross_page_contamination_escalates_decision_floor() -> None:
    findings = (
        _finding(MarkCategory.HIDDEN_CONTENT, 4),
        _finding(MarkCategory.PROTECTED, 5, reason=ReasonCode.PROTECTED_MARK),
    )
    report = analyze_cross_page_risk(
        (),
        findings,
        policy_fingerprint="fp",
        artifact_sha256=_ARTIFACT_SHA,
    )
    assert report.decision is PrivacyDecision.BLOCK
    assert ReasonCode.PROTECTED_MARK in report.reason_codes
    assert report.contaminated_pages == (4, 5)
    assert any(
        evidence.source_ref.page_index == 4 for evidence in report.evidence
    )


# ------------------------------------------------------------------------ adapters
def test_pdf_annotations_acroform_and_embedded_files_are_flagged(tmp_path: Path) -> None:
    source = tmp_path / "complex.pdf"
    extra = (
        b"\n/AcroForm << /Fields [6 0 R] >>\n"
        b"/Names << /EmbeddedFiles << /Filespec 7 0 R >> >>\n"
        b"/Annots [8 0 R] /Subtype /Text /Subtype /FreeText "
        b"/Subtype /Popup /Subtype /Link\n"
        b"/Outlines << /Title (confidential alice@example.com) >>\n"
    )
    _make_pdf(source, extra)
    result = _inspect(source)
    hidden = set(result.hidden_content_types)
    assert {"acroform", "acroform_fields", "embedded_files", "embedded_file_spec"}.issubset(
        hidden
    )
    assert "pdf_annotation_text" in hidden
    assert "pdf_annotation_link" in hidden
    assert "pdf_outline_sensitive_text" in hidden


def test_pdf_encrypted_document_fails_closed(tmp_path: Path) -> None:
    source = tmp_path / "encrypted.pdf"
    _make_pdf(source)
    data = source.read_bytes().replace(
        b"trailer\n<< /Size 6 /Root 1 0 R >>",
        b"trailer\n<< /Size 6 /Root 1 0 R /Encrypt 6 0 R >>",
    )
    source.write_bytes(data)
    result = _inspect(source)
    assert result.decision is PrivacyDecision.BLOCK
    assert ReasonCode.PROTECTED_MARK in result.reason_codes
    assert "pdf_encryption" in result.hidden_content_types
    assert result.blocks == ()


def test_docx_tracked_changes_footnotes_hyperlinks_and_embeddings(
    tmp_path: Path,
) -> None:
    source = tmp_path / "complex.docx"
    _make_docx_complex(source)
    result = _inspect(source)
    hidden = set(result.hidden_content_types)
    assert {"tracked_insertion", "tracked_deletion"}.issubset(hidden)
    assert {"word_footnotes", "word_embeddings", "docx_external_relationship"}.issubset(
        hidden
    )
    assert any(finding.category is MarkCategory.CODE_ID for finding in result.findings)


def test_pptx_layout_sensitive_text_and_charts_are_flagged(tmp_path: Path) -> None:
    from pptx import Presentation

    source = tmp_path / "deck.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Visible title"
    presentation.save(source)
    _append_zip_entry(source, "ppt/charts/chart1.xml", b"<chart/>")
    _append_zip_entry(
        source,
        "ppt/slideLayouts/slideLayout99.xml",
        b'<?xml version="1.0"?>'
        b'<p:sldLayout xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        b'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        b"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>"
        b"Confidential alice@example.com"
        b"</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sldLayout>",
    )
    result = _inspect(source)
    hidden = set(result.hidden_content_types)
    assert "pptx_layout_sensitive_text" in hidden
    assert "pptx_charts" in hidden


def test_text_zero_width_and_bidi_characters_are_hidden(tmp_path: Path) -> None:
    source = tmp_path / "bidi.md"
    source.write_text("# Title\n\nhello\u200bworld\u202eevil\n", encoding="utf-8")
    result = _inspect(source)
    assert "text_invisible_control_chars" in result.hidden_content_types
    projected = "\n".join(str(block.text) for block in result.blocks)
    assert "\u200b" not in projected
    assert "\u202e" not in projected


def test_asr_forces_hf_offline_even_when_preconfigured_zero(tmp_path: Path) -> None:
    directory, hashes = _model_dir(tmp_path)
    os.environ["HF_HUB_OFFLINE"] = "0"
    FasterWhisperLocalAsrBackend(
        model_dir=directory,
        expected_file_sha256s=hashes,
        whisper_module=_FAKE_MODULE,
    )
    assert os.environ["HF_HUB_OFFLINE"] == "1"


def test_asr_requires_pinned_hashes_and_exact_relative_paths(tmp_path: Path) -> None:
    directory, hashes = _model_dir(tmp_path)
    unpinned = FasterWhisperLocalAsrBackend(
        model_dir=directory, expected_file_sha256s={}, whisper_module=_FAKE_MODULE
    )
    status, reason = unpinned.health_check()
    assert status is SupportStatus.UNAVAILABLE
    assert "SHA-256" in reason

    wrong_path = FasterWhisperLocalAsrBackend(
        model_dir=directory,
        expected_file_sha256s={
            "nested/config.json": hashes["config.json"],
            "model.bin": hashes["model.bin"],
        },
        whisper_module=_FAKE_MODULE,
    )
    status, reason = wrong_path.health_check()
    assert status is SupportStatus.UNAVAILABLE
    assert "missing" in reason


def test_asr_reverifies_model_before_load_and_never_uses_cached_bytes(
    tmp_path: Path,
) -> None:
    directory, hashes = _model_dir(tmp_path)
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF....WAVE")
    backend = FasterWhisperLocalAsrBackend(
        model_dir=directory,
        expected_file_sha256s=hashes,
        whisper_module=_FAKE_MODULE,
    )
    assert backend.is_available() is True
    (directory / "model.bin").write_bytes(b"tampered after init")
    result = backend.transcribe_offline(audio, job_id="job_asr", source_id="src")
    assert result.support_status is SupportStatus.UNAVAILABLE
    assert "SHA-256" in result.reason


def test_cross_page_detects_cjk_and_table_only_splits_and_normalizes_pages(
    tmp_path: Path,
) -> None:
    key_blocks = [
        DocumentBlock(block_id="a", block_type=BlockType.PARAGRAPH, text="token sk-proj-ABC"),
        DocumentBlock(block_id="b", block_type=BlockType.PARAGRAPH, text="DEFGHIJKLMNOP"),
    ]
    report = analyze_cross_page_risk(
        key_blocks,
        (),
        policy_fingerprint="fp",
        artifact_sha256="a" * 64,
        job_id="job-x",
        source_id="src-x",
    )
    assert any(f.category is MarkCategory.CODE_ID for f in report.split_findings)
    assert report.split_findings[0].source.job_id == "job-x"

    table_only = [
        DocumentBlock(
            block_id="c", block_type=BlockType.TABLE, table_rows=[["sk-proj-ABC"]]
        ),
        DocumentBlock(
            block_id="d", block_type=BlockType.TABLE, table_rows=[["DEFGHIJKLMNOP"]]
        ),
    ]
    report = analyze_cross_page_risk(
        table_only, (), policy_fingerprint="fp", artifact_sha256="c" * 64
    )
    assert any(f.category is MarkCategory.CODE_ID for f in report.split_findings)

    headers = [
        DocumentBlock(
            block_id=f"h{i}",
            block_type=BlockType.PARAGRAPH,
            text=f"Acme Report\nPage {i + 1}",
        )
        for i in range(3)
    ]
    report = analyze_cross_page_risk(
        headers, (), policy_fingerprint="fp", artifact_sha256="b" * 64
    )
    assert report.repeated_headers
    assert report.decision is PrivacyDecision.REVIEW


def test_subtitle_semantic_context_matches_document_adapter_policy(
    tmp_path: Path, monkeypatch
) -> None:
    import video_scribe.privacy.subtitle_privacy as subtitle_privacy

    captured: dict[str, object] = {}

    class _DummyDetector:
        def detect_text_findings(self, text, *, source, context):
            captured["context"] = context
            return []

    monkeypatch.setattr(
        subtitle_privacy, "CompositeSemanticDetector", lambda: _DummyDetector()
    )
    config = PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        default_decision=PrivacyDecision.ALLOW,
        require_authorization=False,
        approved_destinations=[],
    )
    config = config.model_copy(
        update={
            "semantic": config.semantic.model_copy(
                update={
                    "enabled_languages": ["en", "zh"],
                    "min_confidence_for_auto_redact": 0.66,
                }
            )
        }
    )
    subtitle_privacy.sanitize_subtitle_cues(
        [{"text": "hello world", "start_sec": 0.0, "end_sec": 1.0}],
        privacy_config=config,
        job_id="job1",
        source_id="src1",
        source_classification=SourceClassification.PUBLIC,
    )
    context = captured["context"]
    assert context.multilingual_enabled is True
    assert context.enabled_languages == ("en", "zh")
    assert context.min_confidence_for_auto_redact == 0.66


def test_text_adapter_strips_unclosed_html_comment_to_eof(tmp_path: Path) -> None:
    path = tmp_path / "leak.txt"
    path.write_text("visible line\n<!-- hidden secret tail", encoding="utf-8")
    result = _inspect(path)
    assert "html_comment_unclosed" in result.hidden_content_types
    projected = "\n".join(str(block.text) for block in result.blocks)
    assert "hidden secret tail" not in projected
