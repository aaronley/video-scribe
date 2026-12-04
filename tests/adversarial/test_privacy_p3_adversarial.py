"""Phase 15 Track 3D adversarial tests for the Privacy Shield P3 surface."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from video_scribe import privacy as privacy_pkg
from video_scribe.batch import run_batch_collection
from video_scribe.config import (
    AppConfig,
    CustomSemanticRuleConfig,
    PrivacyConfig,
    PrivacyProjectionConfig,
    PrivacyPseudonymizationConfig,
    PrivacySemanticPolicyConfig,
)
from video_scribe.export import ExportFormat, ExportOptions, export_document
from video_scribe.export.docx import _needs_dedicated_pandoc_input, export_docx
from video_scribe.export.privacy_export import (
    export_local_restored_document,
    privacy_view_banner_text,
)
from video_scribe.ingest.subtitles import SubtitleCue, transcribe_video_audio
from video_scribe.mcp.server import MCPPrivacyFilter, MCPToolError, VideoScribeMCPServer
from video_scribe.privacy.adapters import (
    inspect_and_project_document,
    validate_zip_archive_safety,
)
from video_scribe.privacy.batch_privacy import (
    is_child_privacy_reuse_valid,
    merge_collection_privacy_views,
    sanitize_collection_provenance_and_warnings,
)
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PreparedFrameArtifact,
    PrivacyFinding,
    PrivacyKeystoreError,
    PrivacyPolicyError,
    PrivacyValidationError,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.projection import FigureCropCandidate, build_structured_projection
from video_scribe.privacy.pseudonymizer import (
    EncryptedMappingStore,
    Pseudonymizer,
    _decode_text,
    restore_locally,
    validate_cloud_placeholders,
)
from video_scribe.privacy.subtitle_privacy import sanitize_subtitle_cues
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    NormBBox,
    PrivacyViewMetadata,
)
from video_scribe.schemas.export import ExportResult
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
    SourceRef,
)
from video_scribe.state.store import JobStore

CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
CANARY_EMP = "CANARY_EMP_88120"
CANARY_CREDENTIAL = "sk-fake-canary-00000000000000000000"
RAW_VIDEO = "C:/private/recordings/secret-client-meeting.mp4"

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


# --------------------------------------------------------------------- helpers
def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).isoformat()


def _auth(
    job_id: str = "job_adv",
    *,
    purposes: tuple[RequestPurpose, ...] = (RequestPurpose.RECOGNIZE_BATCH,),
    categories: tuple[MarkCategory, ...] = (MarkCategory.TEXT_ENTITY,),
    destinations: tuple[str, ...] = ("cloud-1",),
    grantor: str = "owner",
) -> AuthorizationRecord:
    return AuthorizationRecord(
        authorization_id=f"auth_{job_id}",
        job_id=job_id,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner" if grantor == "owner" else "user_confirmed",
        allowed_categories=categories,
        allowed_purposes=purposes,
        allowed_destination_ids=destinations,
        issued_at_utc=_iso(timedelta(minutes=-1)),
        expires_at_utc=_iso(timedelta(hours=1)),
    )


def _policy(
    *,
    mode: PrivacyMode = PrivacyMode.STANDARD,
    require_authorization: bool = False,
) -> PrivacyPolicyEngine:
    return PrivacyPolicyEngine(
        PrivacyConfig(
            enabled=True,
            mode=mode,
            default_decision=PrivacyDecision.ALLOW,
            require_authorization=require_authorization,
        )
    )


def _inspect(path: Path, policy: PrivacyPolicyEngine | None = None):
    return inspect_and_project_document(
        path,
        job_id="job_doc_001",
        source_id="src_doc_001",
        policy_engine=policy or _policy(),
        source_classification=SourceClassification.PUBLIC,
    )


def _job_store(tmp_path: Path, job_id: str = "job_adv") -> tuple[JobStore, Path]:
    job_dir = tmp_path / "work" / job_id
    store = JobStore(job_dir)
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=_policy().policy_fingerprint,
    )
    (job_dir / "privacy").mkdir(parents=True, exist_ok=True)
    return store, job_dir


def _provider(
    tmp_path: Path,
    job_dir: Path,
    store: JobStore,
    *,
    key_name: str = "mapping.key",
) -> LocalKeyProvider:
    return LocalKeyProvider(
        key_file_path=tmp_path / "keys" / key_name,
        work_dir=job_dir,
        state_db_path=store.state_db_path,
        prefer_keyring=False,
    )


def _mapping_store(
    job_dir: Path,
    store: JobStore,
    provider: LocalKeyProvider,
    *,
    job_id: str = "job_adv",
    scope: str = "job",
) -> EncryptedMappingStore:
    return EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id=job_id,
        scope=scope,
        key_provider=provider,
        state_store=store,
    )


def _config(
    *,
    allow_crops: bool = True,
    max_crops: int = 6,
    min_retention: float = 0.0,
) -> PrivacyConfig:
    return PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        default_decision=PrivacyDecision.ALLOW,
        require_authorization=True,
        allow_unapproved_destinations=True,
        pseudonymization=PrivacyPseudonymizationConfig(
            enabled=True, allow_persistent=True, encrypt_at_rest=True
        ),
        projection=PrivacyProjectionConfig(
            allow_authorized_figure_crops=allow_crops,
            max_figure_crops_per_batch=max_crops,
            min_body_retention_ratio=min_retention,
        ),
    )


def _block(text: str = "safe body", *, block_id: str = "b1") -> DocumentBlock:
    return DocumentBlock(block_id=block_id, block_type=BlockType.PARAGRAPH, text=text)


def _png(width: int = 200, height: int = 100) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _artifact(
    engine: PrivacyPolicyEngine,
    *,
    frame_id: str = "f1",
    png: bytes | None = None,
    tmp_path: Path | None = None,
) -> PreparedFrameArtifact:
    payload = png or _png()
    reference = SanitizedArtifactRef(
        artifact_id=f"art-{frame_id}",
        source_id="src-1",
        frame_id=frame_id,
        content_type="image/png",
        sha256=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
        policy_fingerprint=engine.policy_fingerprint,
    )
    return PreparedFrameArtifact(
        artifact_ref=reference,
        output_path=(tmp_path or Path(".")) / "z1" / f"{frame_id}.png",
        frozen_bytes=payload,
    )


def _payload(body: dict[str, Any]) -> ImmutableOutboundPayload:
    return ImmutableOutboundPayload(
        method="POST",
        normalized_url="https://api.example.com/v1/chat",
        destination_id="cloud-1",
        model_id="model-x",
        purpose=RequestPurpose.RECOGNIZE_BATCH,
        content_type="application/json; charset=utf-8",
        body_bytes=json.dumps(body).encode("utf-8"),
        job_id="job_adv",
    )


def _view(
    engine: PrivacyPolicyEngine,
    *,
    kind: str = "sanitized",
    shareable: bool = True,
    scope: str | None = "job",
) -> PrivacyViewMetadata:
    if kind == "local_full":
        shareable = False
    return PrivacyViewMetadata(
        view_kind=kind,  # type: ignore[arg-type]
        policy_fingerprint=engine.policy_fingerprint,
        restored=False,
        shareable_external=shareable,
        mapping_scope=scope,
        origin_kind="local_pipeline",
    )


def _doc(
    *,
    job_id: str = "job_adv",
    blocks: list[DocumentBlock] | None = None,
    view: PrivacyViewMetadata | None = None,
    title: str = "",
    source_video: str = RAW_VIDEO,
) -> MergedDocument:
    return MergedDocument(
        job_id=job_id,
        title=title,
        source_video=source_video,
        blocks=blocks or [],
        privacy_view=view,
    )


def _make_pdf(path: Path, *, text: str = "Hello World", extra: str = "") -> None:
    content = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode()
    _write_pdf(path, content, extra=extra)


def _write_pdf(path: Path, content: bytes, *, extra: str = "") -> None:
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
    document_rels: bytes | None = None,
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
            document_rels
            or (
                b'<?xml version="1.0" encoding="UTF-8"?><Relationships '
                b'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
            ),
        )
        for name, payload in (extra_entries or {}).items():
            archive.writestr(name, payload)


def _append_zip_entry(path: Path, name: str, payload: bytes) -> None:
    temporary = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(
        temporary, "w", zipfile.ZIP_DEFLATED
    ) as target:
        for info in source.infolist():
            target.writestr(info, source.read(info.filename))
        target.writestr(name, payload)
    temporary.replace(path)


# ------------------------------------------------- T16/T23 keystore and crypto
def test_cross_job_mapping_swap_and_cross_scope_replay_rejected(tmp_path: Path) -> None:
    store_a, job_a = _job_store(tmp_path, "job_a")
    store_b, job_b = _job_store(tmp_path, "job_b")
    provider_a = _provider(tmp_path, job_a, store_a, key_name="a.key")
    provider_b = _provider(tmp_path, job_b, store_b, key_name="b.key")
    mapping_a = _mapping_store(job_a, store_a, provider_a, job_id="job_a")
    mapping_b = _mapping_store(job_b, store_b, provider_b, job_id="job_b")
    mapping_a.save({"[EMAIL_001]": {"plaintext": CANARY_EMAIL, "tag": "EMAIL_001"}})
    assert mapping_a.exists()
    (job_b / "privacy" / "mappings.enc").write_bytes(mapping_a.path.read_bytes())

    with pytest.raises(PrivacyKeystoreError):
        mapping_b.load(expected_job_id="job_b")

    with pytest.raises(PrivacyKeystoreError):
        mapping_a.load(expected_scope="collection:col_001")


def test_gcm_tampering_and_header_corruption_fail_closed(tmp_path: Path) -> None:
    store, job_dir = _job_store(tmp_path)
    provider = _provider(tmp_path, job_dir, store)
    mapping = _mapping_store(job_dir, store, provider)
    mapping.save({"[EMAIL_001]": {"plaintext": CANARY_EMAIL, "tag": "EMAIL_001"}})
    good_envelope = json.loads(mapping.path.read_text(encoding="utf-8"))

    def _write(**updates: Any) -> None:
        envelope = dict(good_envelope)
        envelope.update(updates)
        mapping.path.write_text(json.dumps(envelope), encoding="utf-8")

    _write(ciphertext_b64=good_envelope["ciphertext_b64"][:-2] + "AA")
    with pytest.raises(PrivacyKeystoreError):
        mapping.load()

    _write(magic="VSMP0")
    with pytest.raises(PrivacyKeystoreError):
        mapping.load()

    _write(format_version=2)
    with pytest.raises(PrivacyKeystoreError):
        mapping.load()

    _write(nonce_b64="AAAA")
    with pytest.raises(PrivacyKeystoreError):
        mapping.load()

    _write(mapping_version=99)
    with pytest.raises(PrivacyKeystoreError):
        mapping.load()


def test_mapping_version_rollback_rejected(tmp_path: Path) -> None:
    store, job_dir = _job_store(tmp_path)
    provider = _provider(tmp_path, job_dir, store)
    mapping = _mapping_store(job_dir, store, provider)
    mapping.save({"[EMAIL_001]": {"plaintext": CANARY_EMAIL, "tag": "EMAIL_001"}})
    old_bytes = mapping.path.read_bytes()
    mapping.save(
        {"[EMAIL_001]": {"plaintext": CANARY_EMAIL, "tag": "EMAIL_001"}},
        mapping_version=2,
    )
    mapping.path.write_bytes(old_bytes)

    with pytest.raises(PrivacyKeystoreError):
        mapping.load(min_mapping_version=1)


def test_persistent_key_and_location_rules_fail_closed(tmp_path: Path) -> None:
    store, job_dir = _job_store(tmp_path)
    ephemeral = LocalKeyProvider(
        work_dir=job_dir,
        state_db_path=store.state_db_path,
        prefer_keyring=False,
        allow_memory_fallback=True,
    )
    persistent_store = EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id="job_adv",
        key_provider=ephemeral,
        state_store=store,
    )
    with pytest.raises(PrivacyKeystoreError):
        persistent_store.save({"[EMAIL_001]": {"plaintext": CANARY_EMAIL}})

    with pytest.raises(PrivacyKeystoreError):
        LocalKeyProvider(
            key_file_path=job_dir / "inside.key",
            work_dir=job_dir,
            state_db_path=store.state_db_path,
            prefer_keyring=False,
        )

    with pytest.raises(PrivacyKeystoreError):
        LocalKeyProvider(
            key_file_path=job_dir / "privacy" / "inside.key",
            work_dir=job_dir,
            state_db_path=store.state_db_path,
            prefer_keyring=False,
        )

    provider = _provider(tmp_path, job_dir, store)
    with pytest.raises(PrivacyKeystoreError):
        provider.require_persistent_storage_for_path(tmp_path / "sub" / "mappings.enc")


def test_missing_cryptography_fails_closed_with_detector_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, job_dir = _job_store(tmp_path)
    provider = _provider(tmp_path, job_dir, store)
    mapping = _mapping_store(job_dir, store, provider)
    monkeypatch.setattr("video_scribe.privacy.pseudonymizer._AESGCM", None)
    with pytest.raises(PrivacyKeystoreError) as excinfo:
        mapping.save({"[EMAIL_001]": {"plaintext": CANARY_EMAIL}})
    assert ReasonCode.DETECTOR_UNAVAILABLE in excinfo.value.reason_codes
    assert not mapping.exists()


def test_escape_decode_torture_round_trips_noncanonical_inputs() -> None:
    cases = [
        "[[VS_ESC:a]b]]",
        "[[VS_ESC:[PERSON_001]]]",
        "[[VS_ESC:hello",
        "[COMPANY_001]",
        "prefix [[VS_ESC:unknown-suffix",
    ]
    for value in cases:
        encoded = privacy_pkg.escape_literal_placeholders(value)
        assert _decode_text(encoded, {}) == value


@pytest.mark.parametrize("value", ["[[VS_ESC:ESC]]", "[[VS_ESC:COMPANY_001]]"])
def test_escape_decode_canonical_tokens_are_bijective(value: str) -> None:
    encoded = privacy_pkg.escape_literal_placeholders(value)
    assert _decode_text(encoded, {}) == value


def test_protected_secret_and_credential_findings_hard_block() -> None:
    pseudo = Pseudonymizer(job_id="job_adv")
    cases = [
        ("TOP SECRET", MarkCategory.PROTECTED, ReasonCode.PROTECTED_MARK),
        ("needle", MarkCategory.SECRET_BODY, ReasonCode.SECRET_BODY),
        (CANARY_CREDENTIAL, MarkCategory.SECRET_BODY, ReasonCode.CREDENTIAL_DETECTED),
    ]
    for text, category, reason in cases:
        finding = PrivacyFinding(
            finding_id=f"finding_{reason.value}",
            source=SourceRef(job_id="job_adv", source_id="src_001"),
            category=category,
            confidence=0.99,
            detector_id="test.detector",
            detector_version="1",
            text_span=(0, len(text)),
            policy_reason=reason,
        )
        with pytest.raises(PrivacyPolicyError) as excinfo:
            pseudo.pseudonymize_text(text, [finding])
        assert excinfo.value.decision is PrivacyDecision.BLOCK
        assert reason in excinfo.value.reason_codes


def test_cloud_placeholder_mutation_flags_only_affected_blocks() -> None:
    from video_scribe.privacy.pseudonymizer import validate_cloud_placeholders

    doc = _doc(
        blocks=[
            _block("safe paragraph", block_id="safe"),
            _block("forged [PERSON_999] here", block_id="unknown"),
            _block("mutated [person_001]", block_id="lower"),
            _block("mutated [PERSON_1]", block_id="short"),
            _block("unclosed [PERSON_001", block_id="unclosed"),
            _block("zero [\u200bPERSON_001]", block_id="zero"),
            _block("full ［PERSON_001］", block_id="full"),
            _block("broken [[VS_ESC:broken", block_id="escape"),
        ],
        title="Title [PERSON_001",
    )
    report = validate_cloud_placeholders(doc, frozenset())
    assert report.valid is False
    assert "[PERSON_999]" in report.unknown_placeholders
    assert report.malformed_escapes
    assert report.title_anomalies
    affected = set(report.ambiguous_block_ids)
    assert "safe" not in affected
    assert {"unknown", "lower", "short", "unclosed", "zero", "full", "escape"} <= affected
    assert "safe paragraph" not in " ".join(report.unknown_placeholders)


# ------------------------------------------------------- T18 projection evasion
def test_split_crop_union_area_over_limit_is_rejected(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config())
    artifact = _artifact(engine, frame_id="f1", tmp_path=tmp_path)
    bbox_a = NormBBox(x1=0.0, y1=0.0, x2=0.75, y2=0.8)
    bbox_b = NormBBox(x1=0.25, y1=0.2, x2=1.0, y2=1.0)
    result = build_structured_projection(
        [_block("safe body")],
        job_id="job_adv",
        source_id="src-1",
        policy_engine=engine,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        candidate_figure_crops=[
            FigureCropCandidate(frame_id="f1", bbox_norm=bbox_a),
            FigureCropCandidate(frame_id="f1", bbox_norm=bbox_b),
        ],
        z1_artifacts_by_frame={"f1": artifact},
        config=engine.config,
    )
    assert len(result.authorized_crops) <= 1
    assert result.decision is not PrivacyDecision.ALLOW
    assert ReasonCode.CONTENT_LOSS in result.reason_codes


def test_tampered_z1_artifact_bytes_are_rejected(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config())
    artifact = _artifact(engine, frame_id="f1", tmp_path=tmp_path)
    tampered = replace(artifact, frozen_bytes=b"not-the-frozen-frame")
    result = build_structured_projection(
        [_block("safe body")],
        job_id="job_adv",
        source_id="src-1",
        policy_engine=engine,
        authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        candidate_figure_crops=[
            FigureCropCandidate(
                frame_id="f1",
                bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.3, y2=0.3),
            )
        ],
        z1_artifacts_by_frame={"f1": tampered},
        config=engine.config,
    )
    assert result.authorized_crops == ()


def test_validator_blocks_disallowed_and_excess_figure_crops() -> None:
    body = {
        "structured_projection": True,
        "blocks": [{"block_id": "b1", "block_type": "paragraph", "text": "safe"}],
        "figures": [
            {
                "frame_id": "f1",
                "bbox_norm": [0.1, 0.1, 0.2, 0.2],
                "data_uri": "data:image/png;base64,AA==",
            },
            {
                "frame_id": "f2",
                "bbox_norm": [0.1, 0.1, 0.2, 0.2],
                "data_uri": "data:image/png;base64,AA==",
            },
        ],
    }
    payload = _payload(body)

    disabled = PrivacyValidator(PrivacyPolicyEngine(_config(allow_crops=False)))
    result = disabled.validate_candidate_request(payload)
    assert result.decision is PrivacyDecision.BLOCK
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in result.reason_codes

    limited = PrivacyValidator(PrivacyPolicyEngine(_config(max_crops=1)))
    result = limited.validate_candidate_request(payload)
    assert result.decision is PrivacyDecision.BLOCK
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in result.reason_codes


def test_validator_path_patterns_catch_local_paths_but_not_url_paths() -> None:
    validator = PrivacyValidator(PrivacyPolicyEngine(_config()))

    def _codes(text: str) -> set[ReasonCode]:
        found: list[ReasonCode] = []

        def require(_decision: PrivacyDecision, *codes: ReasonCode) -> None:
            found.extend(codes)

        validator._scan_text(text, (), require)
        return set(found)

    for path in [
        "C:/secret/a.txt",
        "\\\\fileserver\\share\\a.pdf",
        "/tmp/leak.txt",
        "/var/secret.md",
    ]:
        assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT in _codes(path)
    assert ReasonCode.RESIDUAL_SENSITIVE_CONTENT not in _codes(
        "https://api.example.com/v1/var/items"
    )


# ------------------------------------------------- T03/T04/T19/T28 parsers
def test_owner_password_pdf_is_blocked_before_pdfplumber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "locked.pdf"
    _make_encrypted_pdf(path)

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("pdfplumber must not run on encrypted PDFs")

    monkeypatch.setattr("pdfplumber.open", _boom)
    result = _inspect(path)
    assert result.decision is PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert ReasonCode.PROTECTED_MARK in result.reason_codes


def test_pdf_incremental_update_and_active_content_are_blocked(tmp_path: Path) -> None:
    increment = tmp_path / "incremental.pdf"
    _make_pdf(increment, text="Visible body")
    increment.write_bytes(increment.read_bytes() + b"\n%%EOF\n")
    result = _inspect(increment)
    assert "incremental_update" in result.hidden_content_types

    active = tmp_path / "active.pdf"
    _make_pdf(
        active,
        text="Visible body",
        extra="\n% /JavaScript /OpenAction /EmbeddedFiles /URI /AA\n",
    )
    result = _inspect(active)
    assert result.decision is PrivacyDecision.BLOCK
    assert {"javascript", "embedded_files", "pdf_external_uri"} <= set(
        result.hidden_content_types
    )


def test_pdf_white_and_invisible_text_is_excluded(tmp_path: Path) -> None:
    path = tmp_path / "hidden.pdf"
    content = (
        b"BT /F1 12 Tf 72 700 Td (Visible body) Tj ET\n"
        b"BT /F1 12 Tf 1 1 1 rg 72 680 Td (HIDDEN_WHITE) Tj ET\n"
        b"BT /F1 12 Tf 3 Tr 72 660 Td (HIDDEN_INVISIBLE) Tj ET"
    )
    _write_pdf(path, content)
    result = _inspect(path)
    text = " ".join(block.text for block in result.blocks)
    assert "Visible body" in text
    assert "HIDDEN_WHITE" not in text
    assert "HIDDEN_INVISIBLE" not in text
    assert "pdf_hidden_text" in result.hidden_content_types


def test_docx_hidden_deleted_fields_and_comments_are_excluded(tmp_path: Path) -> None:
    path = tmp_path / "hidden.docx"
    body = (
        f'<w:document xmlns:w="{_DOCX_W_NS}"><w:body>'
        "<w:p><w:r><w:t>Visible paragraph</w:t></w:r></w:p>"
        "<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>HIDDEN_VANISH</w:t></w:r></w:p>"
        "<w:p><w:del><w:r><w:t>DELETED_SECRET</w:t></w:r></w:del></w:p>"
        "<w:p><w:moveFrom><w:r><w:t>MOVED_SECRET</w:t></w:r></w:moveFrom></w:p>"
        '<w:p><w:fldSimple w:instr="INCLUDEPICTURE &quot;C:\\secret.png&quot;">'
        "<w:r><w:t>FIELD_SECRET</w:t></w:r></w:fldSimple></w:p>"
        "</w:body></w:document>"
    )
    rels = (
        b'<?xml version="1.0" encoding="UTF-8"?><Relationships '
        b'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/'
        b'2006/relationships/hyperlink" Target="https://evil.example.com/x" '
        b'TargetMode="External"/></Relationships>'
    )
    _make_docx(
        path,
        body_xml=body,
        document_rels=rels,
        extra_entries={
            "word/comments.xml": (
                f'<w:comments xmlns:w="{_DOCX_W_NS}"><w:comment w:id="0">'
                "<w:p><w:r><w:t>COMMENT_SECRET</w:t></w:r></w:p></w:comment></w:comments>"
            ).encode()
        },
    )
    result = _inspect(path)
    text = " ".join(block.text for block in result.blocks)
    assert "Visible paragraph" in text
    for secret in [
        "HIDDEN_VANISH",
        "DELETED_SECRET",
        "MOVED_SECRET",
        "FIELD_SECRET",
        "COMMENT_SECRET",
    ]:
        assert secret not in text
    hidden = set(result.hidden_content_types)
    assert {"hidden_run", "tracked_deletion", "external_field"} <= hidden
    assert "word_comments" in hidden
    assert "docx_external_relationship" in hidden


def test_docx_macro_and_xxe_fail_closed(tmp_path: Path) -> None:
    macro = tmp_path / "macro.docx"
    _make_docx(macro, extra_entries={"word/vbaProject.bin": b"macro"})
    result = _inspect(macro)
    assert result.decision is PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert ReasonCode.PROTECTED_MARK in result.reason_codes

    xxe = tmp_path / "xxe.docx"
    body = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        f'<w:document xmlns:w="{_DOCX_W_NS}"><w:body>'
        "<w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>"
    )
    _make_docx(xxe, body_xml=body, utf16=True)
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(xxe)
    result = _inspect(xxe)
    assert result.decision is PrivacyDecision.BLOCK
    assert result.blocks == ()


def test_pptx_hidden_slide_notes_offslide_and_macro_are_handled(tmp_path: Path) -> None:
    from pptx import Presentation

    path = tmp_path / "hidden.pptx"
    presentation = Presentation()
    visible = presentation.slides.add_slide(presentation.slide_layouts[1])
    visible.shapes.title.text = "Visible title"
    visible.notes_slide.notes_text_frame.text = "NOTES_SECRET"
    offslide = visible.shapes.add_textbox(-5000000, 100000, 1000000, 500000)
    offslide.text_frame.text = "OFFSLIDE_SECRET"
    hidden = presentation.slides.add_slide(presentation.slide_layouts[1])
    hidden.shapes.title.text = "HIDDEN_SLIDE_SECRET"
    hidden._element.set("show", "0")
    presentation.save(path)

    result = _inspect(path)
    text = " ".join(block.text for block in result.blocks)
    assert "Visible title" in text
    for secret in ["HIDDEN_SLIDE_SECRET", "NOTES_SECRET", "OFFSLIDE_SECRET"]:
        assert secret not in text
    hidden_types = set(result.hidden_content_types)
    assert {"pptx_hidden_slide", "pptx_notes_slides", "pptx_off_slide_shape"} <= hidden_types

    macro = tmp_path / "macro.pptx"
    presentation.save(macro)
    _append_zip_entry(macro, "ppt/vbaProject.bin", b"macro")
    result = _inspect(macro)
    assert result.decision is PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert ReasonCode.PROTECTED_MARK in result.reason_codes


def test_zip_bomb_traversal_duplicate_and_depth_fail_closed(tmp_path: Path) -> None:
    bomb = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("payload.bin", b"\x00" * (2 * 1024 * 1024))
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(bomb)

    traversal = tmp_path / "traversal.zip"
    with zipfile.ZipFile(traversal, "w") as archive:
        archive.writestr("../evil.xml", b"<x/>")
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(traversal)

    duplicates = tmp_path / "duplicates.zip"
    with zipfile.ZipFile(duplicates, "w") as archive:
        archive.writestr("word/document.xml", b"<x/>")
        archive.writestr("word\\document.xml", b"<x/>")
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(duplicates)

    nested_bytes = b"nested"
    for _ in range(18):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("nested.zip", nested_bytes)
        nested_bytes = buffer.getvalue()
    nested = tmp_path / "nested.zip"
    nested.write_bytes(nested_bytes)
    with pytest.raises(PrivacyValidationError):
        validate_zip_archive_safety(nested)


def test_ole2_document_renamed_as_text_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "legacy.txt"
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600)
    result = _inspect(path)
    assert result.decision is PrivacyDecision.BLOCK
    assert result.blocks == ()
    assert ReasonCode.UNSUPPORTED_FORMAT in result.reason_codes


# --------------------------------------------------- T09/T10/T24 subtitles/batch
def test_local_asr_failure_never_falls_back_to_cloud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "dummy.mp4"
    video.write_bytes(b"\x00" * 4096)

    def _must_not_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("cloud ASR path must not run")

    monkeypatch.setattr("video_scribe.ingest.subtitles._post_privacy_audio", _must_not_run)
    monkeypatch.setattr("video_scribe.ingest.subtitles._extract_mono_audio", _must_not_run)

    def _local_failure(_path: Path, _model: str) -> list[SubtitleCue]:
        raise RuntimeError("local decoder failed")

    with pytest.raises(PrivacyPolicyError) as excinfo:
        transcribe_video_audio(
            video,
            cache_dir=tmp_path / "cache",
            base_url="https://api.example.com",
            transcriber_fn=_local_failure,
            privacy_config=_config(),
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        )
    assert ReasonCode.DETECTOR_UNAVAILABLE in excinfo.value.reason_codes
    assert excinfo.value.decision is PrivacyDecision.LOCAL_ONLY


def test_subtitle_credentials_and_confidential_marks_block_cues(tmp_path: Path) -> None:
    config = _config()
    for text, expected in [
        (f"token {CANARY_CREDENTIAL}", ReasonCode.CREDENTIAL_DETECTED),
        ("CONFIDENTIAL roadmap", ReasonCode.PROTECTED_MARK),
    ]:
        result = sanitize_subtitle_cues(
            [SubtitleCue(start_sec=0.0, end_sec=1.0, text=text)],
            privacy_config=config,
            job_id="job_adv",
            source_id="src_001",
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            authorization=_auth(
                purposes=(RequestPurpose.AUDIO_ASR,),
                categories=(MarkCategory.AUDIO_ENTITY,),
            ),
        )
        assert result.decision is PrivacyDecision.BLOCK
        assert result.cues == ()
        assert expected in result.reason_codes


def test_batch_mixed_views_tighten_to_local_full() -> None:
    engine = PrivacyPolicyEngine(_config())
    item_a = SimpleNamespace(item_id="item_a", rel_path="a.md", child_job_id="child_a")
    item_b = SimpleNamespace(item_id="item_b", rel_path="b.md", child_job_id="child_b")
    sanitized = SimpleNamespace(
        item=item_a,
        child_job_id="child_a",
        document=_doc(job_id="child_a", view=_view(engine), blocks=[_block("a")]),
    )
    missing = SimpleNamespace(
        item=item_b,
        child_job_id="child_b",
        document=_doc(job_id="child_b", view=None, blocks=[_block("b")]),
    )
    merged = merge_collection_privacy_views(
        [sanitized, missing],
        global_block_id_map={(0, "b1"): "blk_00001", (1, "b1"): "blk_00002"},
        final_blocks=[_block("a", block_id="blk_00001"), _block("b", block_id="blk_00002")],
    )
    assert merged is not None
    assert merged.view_kind == "local_full"
    assert merged.shareable_external is False

    local_item = SimpleNamespace(
        item=item_b,
        child_job_id="child_b",
        document=_doc(
            job_id="child_b",
            view=_view(engine, kind="local_full", scope=None),
            blocks=[_block("b")],
        ),
    )
    merged = merge_collection_privacy_views(
        [sanitized, local_item],
        global_block_id_map={(0, "b1"): "blk_00001", (1, "b1"): "blk_00002"},
        final_blocks=[_block("a", block_id="blk_00001"), _block("b", block_id="blk_00002")],
    )
    assert merged is not None
    assert merged.view_kind == "local_full"
    assert merged.shareable_external is False


def test_revoked_child_authorization_invalidates_fast_path_reuse(tmp_path: Path) -> None:
    child_dir = tmp_path / "work" / "child_adv"
    store = JobStore(child_dir)
    (child_dir / "privacy").mkdir(parents=True, exist_ok=True)
    config = _config()
    fingerprint = PrivacyPolicyEngine(config).policy_fingerprint
    store.upsert_privacy_job(
        "child_adv",
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
    )
    authorization = _auth("child_adv")
    store.save_privacy_authorization(authorization)
    assert is_child_privacy_reuse_valid(child_dir, "child_adv", config, authorization)

    store.revoke_privacy_authorization(authorization.authorization_id)
    assert not is_child_privacy_reuse_valid(child_dir, "child_adv", config, authorization)


def test_collection_provenance_and_warnings_are_scrubbed(tmp_path: Path) -> None:
    root = tmp_path / "collection_root"
    item = SimpleNamespace(
        item_id="item_secret",
        rel_path="private/secret-client-meeting.md",
        source_path=str(root / "private" / "secret-client-meeting.md"),
        child_job_id="child_secret",
        chapter_title="Secret Client Meeting",
    )
    entries = [
        SimpleNamespace(
            item=item,
            child_job_id="child_secret",
            document=_doc(job_id="child_secret", view=None),
        )
    ]
    provenance = {
        "schema_version": 1,
        "collection_id": "col_001",
        "root_dir": str(root),
        "sources": [
            {
                "item_id": "item_secret",
                "rel_path": "private/secret-client-meeting.md",
                "source_path": str(root / "private" / "secret-client-meeting.md"),
                "chapter_title": "Secret Client Meeting",
                "child_job_id": "child_secret",
            }
        ],
        "blocks": [{"global_block_id": "blk_00001", "block_id": "b1", "source_path": str(root)}],
    }
    warnings = [
        f"skipped {root / 'private' / 'secret-client-meeting.md'}",
        "child child_secret failed",
        "item item_secret missing",
    ]
    scrubbed, scrubbed_warnings = sanitize_collection_provenance_and_warnings(
        provenance, warnings, entries, root_dir=root
    )
    serialized = json.dumps(scrubbed, ensure_ascii=False)
    assert "secret-client-meeting" not in serialized
    assert "Secret Client Meeting" not in serialized
    assert "child_secret" not in serialized
    assert "item_secret" not in serialized
    assert scrubbed["blocks"][0]["global_block_id"] == "blk_00001"
    joined = " ".join(scrubbed_warnings)
    assert "secret-client-meeting" not in joined
    assert "child_secret" not in joined
    assert "item_secret" not in joined


# ---------------------------------------------- T22/T27 export and MCP exfiltration
def test_store_and_export_reject_local_full_documents(tmp_path: Path) -> None:
    store, _job_dir = _job_store(tmp_path)
    local_full = _doc(
        view=_view(_policy(), kind="local_full", scope=None),
        blocks=[_block(f"restored {CANARY_EMAIL}")],
    )
    with pytest.raises(ValueError):
        store.save_merged_document(local_full)

    with pytest.raises(PrivacyPolicyError):
        export_document(
            local_full,
            tmp_path / "out",
            ExportOptions(),
            audience="external_sanitized",
        )


def test_restore_refuses_pipeline_output_dir(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    sanitized = _doc(view=_view(_policy()))
    with pytest.raises((ValueError, PrivacyPolicyError)):
        export_local_restored_document(
            sanitized,
            work_dir / "output",
            ExportOptions(),
            authorization=_auth(purposes=(RequestPurpose.BLOCK_REVISION,)),
            work_dir=work_dir,
        )


def _private_mcp_job(
    tmp_path: Path,
    *,
    job_id: str = "job_mcp",
    state: str = "COMPLETE",
    with_row: bool = True,
    document: MergedDocument | None = None,
) -> tuple[VideoScribeMCPServer, Path]:
    work_root = tmp_path / "work"
    job_dir = work_root / job_id
    store = JobStore(job_dir)
    (job_dir / "privacy").mkdir(parents=True, exist_ok=True)
    config = _config()
    if with_row:
        store.upsert_privacy_job(
            job_id,
            privacy_mode=PrivacyMode.STANDARD,
            state=state,
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            policy_fingerprint=PrivacyPolicyEngine(config).policy_fingerprint,
        )
        store.save_privacy_authorization(
            _auth(
                job_id,
                purposes=(RequestPurpose.MCP_RESOURCE_READ,),
                categories=(MarkCategory.AUDIO_ENTITY,),
                destinations=("dest_local",),
            )
        )
    if document is not None:
        store.save_merged_document(document)
    app_config = AppConfig().model_copy(update={"privacy": config})
    server = VideoScribeMCPServer(
        config=app_config,
        work_root=work_root,
        output_root=tmp_path / "output",
    )
    return server, job_dir


def test_mcp_overwritten_output_file_never_leaks_local_full(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config())
    sanitized = _doc(
        view=_view(engine),
        title="Sanitized title",
        blocks=[_block("sanitized body [EMAIL_001]", block_id="b1")],
    )
    server, _job_dir = _private_mcp_job(tmp_path, document=sanitized)
    output_root = tmp_path / "output"
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "job_mcp.md").write_text(
        f"LOCAL FULL VIEW — DO NOT SHARE EXTERNALLY\n{CANARY_EMAIL}\n", encoding="utf-8"
    )
    resource = server._read_resource("videoscribe://jobs/job_mcp/document")
    text = resource["contents"][0]["text"]
    assert CANARY_EMAIL not in text
    assert "privacy_view: sanitized" in text


def test_mcp_batch_privacy_detection_and_gate_states(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    child = work_root / "batch_1" / "items" / "child_1"
    (child / "privacy").mkdir(parents=True)
    config = _config()
    privacy_filter = MCPPrivacyFilter(
        config=config, work_root=work_root, output_root=tmp_path / "output"
    )
    assert privacy_filter.job_is_private("batch_1") is True

    for state in ["NEW", "CLASSIFIED", "imported"]:
        server, _job_dir = _private_mcp_job(
            tmp_path, job_id=f"job_{state.lower()}", state=state
        )
        assert privacy_filter._resource_gate_error(f"job_{state.lower()}") is not None


def test_mcp_deny_without_privacy_row_does_not_raise_fk_error(tmp_path: Path) -> None:
    server, _job_dir = _private_mcp_job(tmp_path, job_id="job_no_row", with_row=False)
    with pytest.raises(MCPToolError):
        server._read_resource("videoscribe://jobs/job_no_row/document")
    # The failure must be the privacy gate, not a SQLite FK IntegrityError.
    try:
        server._read_resource("videoscribe://jobs/job_no_row/document")
    except sqlite3.IntegrityError as exc:  # pragma: no cover - regression guard
        raise AssertionError("MCP audit wrote without a privacy_jobs row") from exc
    except MCPToolError:
        pass


def test_obsidian_and_notion_bundles_contain_no_mapping_or_raw_paths(
    tmp_path: Path,
) -> None:
    engine = PrivacyPolicyEngine(_config())
    doc = _doc(
        view=_view(engine),
        title="Sanitized",
        blocks=[_block("body", block_id="b1")],
    )
    output_dir = tmp_path / "bundles"
    result = export_document(
        doc,
        output_dir,
        ExportOptions(formats=[ExportFormat.OBSIDIAN, ExportFormat.NOTION]),
        audience="external_sanitized",
    )
    assert isinstance(result, ExportResult)
    zips = list(output_dir.glob("*.zip"))
    assert zips
    for archive_path in zips:
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                assert not info.filename.endswith("mappings.enc")
                data = archive.read(info)
                assert CANARY_EMAIL.encode() not in data
                assert RAW_VIDEO.encode() not in data
                assert b"secret-client-meeting" not in data


# ---------------------------------------------- Code R1 regression tests (F-01..F-08)
def test_r1_f01_batch_asr_uses_per_item_authorization_never_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    video_path = input_dir / "lecture.mp4"
    video_path.write_bytes(b"fake-video-bytes" * 128)

    parent_auth = _auth(
        "job_parent",
        purposes=(RequestPurpose.RECOGNIZE_BATCH, RequestPurpose.AUDIO_ASR),
        categories=(MarkCategory.TEXT_ENTITY, MarkCategory.AUDIO_ENTITY),
    )
    child_auth = _auth(
        "job_child_specific",
        purposes=(RequestPurpose.RECOGNIZE_BATCH, RequestPurpose.AUDIO_ASR),
        categories=(MarkCategory.TEXT_ENTITY, MarkCategory.AUDIO_ENTITY),
    )
    app_config = AppConfig().model_copy(update={"privacy": _config()})
    seen_asr_auths: list[AuthorizationRecord | None] = []

    class _FakeChildPipeline:
        def __init__(self, config: AppConfig, auth: AuthorizationRecord | None) -> None:
            self.config = config
            self.privacy_authorization = auth

        def extract(
            self,
            source_path: Path,
            *,
            job_id: str,
            mode: Any,
            output_dir: Path,
            photo_enhance: str | None = None,
            cancel_token: Any = None,
        ) -> Any:
            del source_path, mode, photo_enhance, cancel_token
            doc = _doc(job_id=job_id, view=_view(_policy()), blocks=[_block("safe body")])
            return SimpleNamespace(
                document=doc,
                keyframes=[],
                work_dir=output_dir,
                manifest=SimpleNamespace(video_meta=SimpleNamespace(duration_sec=10.0)),
                keyframe_count=1,
                batch_count=1,
                duration_sec=10.0,
            )

    class _FakeParentPipeline:
        def __init__(self) -> None:
            self.config = app_config
            self.work_root = tmp_path / "parent_work"
            self.privacy_authorization = parent_auth
            self.privacy_gateway = None
            self.recognizer = None
            self.detector_factory = None
            self.stitcher_factory = None
            self.vlm_client = None
            self.frame_source = None

        def _effective_recognition_config(self) -> Any:
            return self.config.recognition

    monkeypatch.setattr(
        "video_scribe.pipeline.VideoScribePipeline",
        lambda config, **kwargs: _FakeChildPipeline(
            config, kwargs.get("privacy_authorization")
        ),
    )

    def _fake_transcribe(*args: Any, **kwargs: Any) -> tuple[list[SubtitleCue], bool]:
        del args
        seen_asr_auths.append(kwargs.get("privacy_authorization"))
        return [SubtitleCue(start_sec=0.0, end_sec=2.0, text="clean transcript")], False

    monkeypatch.setattr("video_scribe.batch.transcribe_video_audio", _fake_transcribe)

    # Case 1: mapped per-item authorization must be forwarded instead of parent_auth.
    run_batch_collection(
        _FakeParentPipeline(),  # type: ignore[arg-type]
        input_dir,
        collection_id="col_mapped",
        work_dir=tmp_path / "work_mapped",
        output_dir=tmp_path / "out_mapped",
        subtitles="auto",
        asr_model="whisper-1",
        generate_report=False,
        continue_on_error=True,
        source_authorizations={"lecture.mp4": child_auth},
    )
    assert seen_asr_auths == [child_auth]
    assert seen_asr_auths[0] is not parent_auth

    # Case 2: empty source_authorizations map must pass None (never borrow parent_auth).
    seen_asr_auths.clear()
    with pytest.raises(PrivacyPolicyError):
        run_batch_collection(
            _FakeParentPipeline(),  # type: ignore[arg-type]
            input_dir,
            collection_id="col_unmapped",
            work_dir=tmp_path / "work_unmapped",
            output_dir=tmp_path / "out_unmapped",
            subtitles="auto",
            asr_model="whisper-1",
            generate_report=False,
            continue_on_error=False,
            source_authorizations={},
        )
    assert seen_asr_auths == [None]


def test_r1_f02_structured_projection_enforces_semantic_policy_rules() -> None:
    sem_cfg = _config().model_copy(
        update={
            "semantic": PrivacySemanticPolicyConfig(
                company_names=["Helios Dynamics"],
                person_names=["Elena Vance"],
                high_sensitivity_terms=["OMEGA_PROJECT_X"],
                custom_rules=[
                    CustomSemanticRuleConfig(
                        rule_id="internal_tag_block",
                        pattern=r"INTERNAL-TAG-\d{4}",
                        category=MarkCategory.PROTECTED,
                        decision_floor=PrivacyDecision.BLOCK,
                    )
                ],
            )
        }
    )
    engine = PrivacyPolicyEngine(sem_cfg)
    pseudo = Pseudonymizer(job_id="job_sem", reversible=True)
    result = build_structured_projection(
        [_block("Helios Dynamics lead Elena Vance presented quarterly notes")],
        job_id="job_sem",
        source_id="src_sem",
        policy_engine=engine,
        authorization=_auth(
            "job_sem",
            categories=(MarkCategory.TEXT_ENTITY,),
        ),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        pseudonymizer=pseudo,
        config=sem_cfg,
    )
    projected_text = result.projected_blocks[0].text
    assert "Helios Dynamics" not in projected_text
    assert "Elena Vance" not in projected_text
    assert "[COMPANY_001]" in projected_text or "[PERSON_001]" in projected_text

    with pytest.raises(PrivacyPolicyError) as secret_exc:
        build_structured_projection(
            [_block("Secret project OMEGA_PROJECT_X briefing")],
            job_id="job_sem",
            source_id="src_sem",
            policy_engine=engine,
            authorization=_auth("job_sem"),
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            pseudonymizer=Pseudonymizer(job_id="job_sem", reversible=True),
            config=sem_cfg,
        )
    assert secret_exc.value.decision is PrivacyDecision.BLOCK
    assert ReasonCode.SECRET_BODY in secret_exc.value.reason_codes

    with pytest.raises(PrivacyPolicyError) as rule_exc:
        build_structured_projection(
            [_block("Leak INTERNAL-TAG-4096 here")],
            job_id="job_sem",
            source_id="src_sem",
            policy_engine=engine,
            authorization=_auth("job_sem"),
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            pseudonymizer=Pseudonymizer(job_id="job_sem", reversible=True),
            config=sem_cfg,
        )
    assert rule_exc.value.decision is PrivacyDecision.BLOCK


def test_r1_f03_restore_rejects_mismatched_pseudonymizer_job_id_and_symlink_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pseudo_a = Pseudonymizer(job_id="job_A", reversible=True)
    sanitized_b = _doc(
        job_id="job_B",
        view=_view(_policy()),
        blocks=[_block("hello [EMAIL_001]")],
    )
    with pytest.raises(PrivacyPolicyError) as excinfo:
        restore_locally(
            sanitized_b,
            pseudonymizer=pseudo_a,
            authorization=_auth("job_B", purposes=(RequestPurpose.BLOCK_REVISION,)),
        )
    assert ReasonCode.AUTHORIZATION_MISSING in excinfo.value.reason_codes

    store, job_dir = _job_store(tmp_path, job_id="job_sym")
    enc_path = job_dir / "privacy" / "mappings.enc"
    enc_path.write_bytes(b"placeholder")
    provider = _provider(tmp_path, job_dir, store, key_name="sym.key")
    enc_store = _mapping_store(job_dir, store, provider, job_id="job_sym", scope="job")
    real_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self == enc_path:
            return True
        return real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    with pytest.raises(PrivacyKeystoreError):
        Pseudonymizer(
            job_id="job_sym",
            scope="job:job_sym",
            allow_persistent=True,
            store=enc_store,
        )


def test_r1_f04_validate_cloud_placeholders_catches_obfuscated_cooccurrence_and_title_unknown() -> (
    None
):
    known = frozenset({"[PERSON_001]"})
    for obfuscated in (
        "[PERSON_001] and [\u200bPERSON_001]",
        "[PERSON_001] and ［PERSON_001］",
    ):
        report = validate_cloud_placeholders(_doc(blocks=[_block(obfuscated)]), known)
        assert report.valid is False
        assert report.malformed_placeholders
        assert report.ambiguous_block_ids == ("b1",)

    title_unknown_report = validate_cloud_placeholders(
        _doc(blocks=[_block("[PERSON_001]")], title="Summary [EMAIL_999]"),
        known,
    )
    assert title_unknown_report.valid is False
    assert "[EMAIL_999]" in title_unknown_report.unknown_placeholders
    assert "[EMAIL_999]" in title_unknown_report.title_anomalies


def test_r1_f05_docx_pandoc_reuse_injects_privacy_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _doc(
        job_id="job_docx",
        view=_view(_policy()),
        title="Docx Title",
        blocks=[_block("body [EMAIL_001]", block_id="b1")],
    )
    options = ExportOptions(prefer_pandoc=True)
    assert (
        _needs_dedicated_pandoc_input(
            doc,
            options,
            effective_export_svg=False,
            effective_render_mermaid=False,
            mermaid_png_map={},
            include_toc=False,
        )
        is True
    )

    out_dir = tmp_path / "docx_out"
    out_dir.mkdir()
    existing_md = out_dir / "existing.md"
    existing_md.write_text("# Docx Title\n\nbody [EMAIL_001]\n", encoding="utf-8")

    captured_inputs: list[str] = []

    def _fake_run_pandoc(
        pandoc: str,
        pandoc_input: Path,
        target: Path,
        output: Path,
        opts: ExportOptions,
        warnings: list[str],
        **kwargs: Any,
    ) -> bool:
        del pandoc, output, opts, warnings, kwargs
        captured_inputs.append(pandoc_input.read_text(encoding="utf-8"))
        target.write_bytes(b"PK\x03\x04fake-docx")
        return True

    monkeypatch.setattr("video_scribe.export.docx._pandoc_executable", lambda: "pandoc")
    monkeypatch.setattr("video_scribe.export.docx._run_pandoc", _fake_run_pandoc)
    monkeypatch.setattr("video_scribe.export.docx._apply_markdown_docx_styles", lambda _p: None)

    export_docx(doc, out_dir, options, markdown_path=existing_md)
    assert len(captured_inputs) == 1
    banner = privacy_view_banner_text(doc)
    assert banner and banner in captured_inputs[0]


def test_r1_f06_rejected_oversized_crop_does_not_pollute_frame_union_budget(
    tmp_path: Path,
) -> None:
    engine = PrivacyPolicyEngine(_config())
    artifact = _artifact(engine, frame_id="f1", tmp_path=tmp_path)
    result = build_structured_projection(
        [_block("safe body")],
        job_id="job_adv",
        source_id="src-1",
        policy_engine=engine,
        authorization=_auth(
            "job_adv",
            categories=(MarkCategory.TEXT_ENTITY,),
        ),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        candidate_figure_crops=[
            FigureCropCandidate(
                frame_id="f1",
                bbox_norm=NormBBox(x1=0.0, y1=0.0, x2=0.99, y2=0.99),
            ),
            FigureCropCandidate(
                frame_id="f1",
                bbox_norm=NormBBox(x1=0.1, y1=0.1, x2=0.3, y2=0.3),
            ),
        ],
        z1_artifacts_by_frame={"f1": artifact},
        config=engine.config,
    )
    assert len(result.authorized_crops) == 1
    assert result.authorized_crops[0].bbox_norm == NormBBox(
        x1=0.1, y1=0.1, x2=0.3, y2=0.3
    )


def test_r1_f07_nested_ooxml_zip_and_case_insensitive_docprops(tmp_path: Path) -> None:
    embedded_buf = io.BytesIO()
    with zipfile.ZipFile(embedded_buf, "w", zipfile.ZIP_DEFLATED) as nested:
        nested.writestr("[Content_Types].xml", _DOCX_CONTENT_TYPES)
        nested.writestr("xl/workbook.xml", b"<workbook/>")
    core_props = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<cp:coreProperties '
        b'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        b'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        b"<dc:creator>Alice Secret</dc:creator>"
        b"</cp:coreProperties>"
    )
    docx_path = tmp_path / "embedded.docx"
    _make_docx(
        docx_path,
        extra_entries={
            "word/embeddings/chart.xlsx": embedded_buf.getvalue(),
            "docprops/core.xml": core_props,
        },
    )
    validate_zip_archive_safety(docx_path)
    result = _inspect(docx_path)
    assert result.decision is not PrivacyDecision.BLOCK
    assert any(f.category is MarkCategory.DOC_METADATA for f in result.findings)


def test_r1_f08_mapping_version_rejects_bool(tmp_path: Path) -> None:
    store, job_dir = _job_store(tmp_path)
    store.upsert_privacy_job(
        "job_adv",
        privacy_mode=PrivacyMode.STANDARD,
        state="NEW",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint="fp_1",
    )
    with pytest.raises(ValueError):
        store.advance_privacy_mapping_version("job_adv", True)

    provider = _provider(tmp_path, job_dir, store, key_name="bool.key")
    enc_store = _mapping_store(job_dir, store, provider, job_id="job_adv", scope="job")
    with pytest.raises(PrivacyKeystoreError):
        enc_store.save({}, mapping_version=True)
