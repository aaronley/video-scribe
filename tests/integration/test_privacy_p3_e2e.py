"""Phase 15 Track 3D end-to-end privacy pipelines (P3).

All network egress goes through the privacy gateway mock transport; no test in
this module performs a real HTTP request.
"""

from __future__ import annotations

import json
import zipfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from docx import Document as DocxDocument
from PIL import Image
from pptx import Presentation
from pypdf import PdfWriter
from typer.testing import CliRunner

from video_scribe.batch_merge import (
    BatchSourceItem,
    CompletedSourceEntry,
    merge_collection_documents,
)
from video_scribe.cli import app as cli_app
from video_scribe.config import (
    AppConfig,
    PrivacyConfig,
    PrivacyProjectionConfig,
    PrivacyPseudonymizationConfig,
)
from video_scribe.export import export_document, export_inspection_report
from video_scribe.export.pdf import render_print_html
from video_scribe.export.privacy_export import (
    LOCAL_FULL_BANNER,
    SANITIZED_BANNER,
    export_local_restored_document,
)
from video_scribe.ingest.subtitles import SubtitleCue, parse_srt
from video_scribe.mcp.server import VideoScribeMCPServer
from video_scribe.privacy import (
    EncryptedMappingStore,
    LocalKeyProvider,
    PrivacyEngine,
    PrivacyGateway,
    PrivacyPolicyEngine,
    PrivacyValidator,
    Pseudonymizer,
    build_structured_outbound_payload,
    build_structured_projection,
    inspect_and_project_document,
    sanitize_subtitle_cues,
    validate_cloud_placeholders,
)
from video_scribe.privacy.batch_privacy import (
    sanitize_collection_provenance_and_warnings,
)
from video_scribe.privacy.keystore import LocalKeyProvider as KeystoreProvider
from video_scribe.privacy.models import PreparedFrameArtifact
from video_scribe.privacy.projection import FigureCropCandidate
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    NormBBox,
    PrivacyViewMetadata,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    RequestPurpose,
    SanitizedArtifactRef,
    SourceClassification,
    SourceRef,
)
from video_scribe.state.store import JobStore

CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
CANARY_EMP = "CANARY_EMP_88120"
CANARY_CREDENTIAL = "sk-fake-canary-00000000000000000000"
RAW_VIDEO = "C:/private/recordings/customer-roadmap-session.mp4"

_CANARY_NEEDLES: tuple[tuple[str, str], ...] = (
    (CANARY_EMAIL, "email_detector"),
    (CANARY_EMP, "employee_id_detector"),
    ("Dana Whitfield", "person_name_detector"),
    ("Northwind Biotech", "company_name_detector"),
)


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).isoformat()


def _auth(
    job_id: str,
    *,
    purposes: tuple[RequestPurpose, ...] = (
        RequestPurpose.RECOGNIZE_BATCH,
        RequestPurpose.MCP_RESOURCE_READ,
        RequestPurpose.AUDIO_ASR,
    ),
    categories: tuple[MarkCategory, ...] = (
        MarkCategory.TEXT_ENTITY,
        MarkCategory.CODE_ID,
        MarkCategory.AUDIO_ENTITY,
    ),
    destinations: tuple[str, ...] = ("cloud-1", "dest_local"),
) -> AuthorizationRecord:
    return AuthorizationRecord(
        authorization_id=f"auth_{job_id}",
        job_id=job_id,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=categories,
        allowed_purposes=purposes,
        allowed_destination_ids=destinations,
        issued_at_utc=_iso(timedelta(minutes=-1)),
        expires_at_utc=_iso(timedelta(hours=1)),
    )


def _privacy_config(*, projection: PrivacyProjectionConfig | None = None) -> PrivacyConfig:
    return PrivacyConfig(
        enabled=True,
        mode=PrivacyMode.STANDARD,
        default_decision=PrivacyDecision.ALLOW,
        require_authorization=True,
        allow_unapproved_destinations=True,
        approved_destinations=[
            ApprovedDestination(
                destination_id="cloud-1",
                trust_class=DestinationTrustClass.APPROVED_CLOUD,
                scheme="https",
                host="api.example.com",
                path_prefix="/v1",
                allowed_models=("model-x",),
                allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
            )
        ],
        pseudonymization=PrivacyPseudonymizationConfig(
            enabled=True,
            allow_persistent=True,
            encrypt_at_rest=True,
        ),
        projection=projection
        or PrivacyProjectionConfig(
            allow_authorized_figure_crops=True,
            max_figure_crops_per_batch=6,
            min_body_retention_ratio=0.0,
        ),
    )


def _finding(text: str, needle: str, detector_id: str, job_id: str) -> PrivacyFinding:
    start = text.index(needle)
    return PrivacyFinding(
        finding_id=f"finding_{detector_id}_{start}",
        source=SourceRef(job_id=job_id, source_id="src_001"),
        category=MarkCategory.TEXT_ENTITY,
        confidence=0.99,
        detector_id=detector_id,
        detector_version="1",
        text_span=(start, start + len(needle)),
    )


def _custom_findings(text: str, job_id: str) -> list[PrivacyFinding]:
    return [
        _finding(text, needle, detector, job_id)
        for needle, detector in _CANARY_NEEDLES
        if needle in text
    ]


def _pseudonymize(text: str, pseudo: Pseudonymizer, job_id: str) -> str:
    return pseudo.pseudonymize_text(text, _custom_findings(text, job_id))


class _AugmentedPseudonymizer(Pseudonymizer):
    """Add explicit canary findings that the deterministic detector does not cover."""

    def pseudonymize_text(
        self,
        text: str,
        findings: Sequence[PrivacyFinding],
        *,
        preserve_syntax: bool = True,
    ) -> str:
        merged = list(findings)
        occupied = [
            finding.text_span
            for finding in findings
            if finding.text_span is not None
        ]
        for extra in _custom_findings(text, self.job_id):
            span = extra.text_span
            assert span is not None
            if any(span[0] < end and start < span[1] for start, end in occupied):
                continue
            merged.append(extra)
            occupied.append(span)
        return super().pseudonymize_text(
            text, merged, preserve_syntax=preserve_syntax
        )


def _png(path: Path) -> bytes:
    Image.new("RGB", (48, 32), (250, 250, 250)).save(path, format="PNG")
    return path.read_bytes()


def _artifact(
    engine: PrivacyPolicyEngine, frame_id: str, png: bytes, path: Path
) -> PreparedFrameArtifact:
    import hashlib

    digest = hashlib.sha256(png).hexdigest()
    reference = SanitizedArtifactRef(
        artifact_id="art_001",
        source_id="src_001",
        frame_id=frame_id,
        content_type="image/png",
        sha256=digest,
        size_bytes=len(png),
        policy_fingerprint=engine.policy_fingerprint,
    )
    return PreparedFrameArtifact(
        artifact_ref=reference, output_path=path, frozen_bytes=png
    )


def _view(
    engine: PrivacyPolicyEngine,
    *,
    scope: str = "job",
    shareable: bool = True,
) -> PrivacyViewMetadata:
    return PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint=engine.policy_fingerprint,
        restored=False,
        shareable_external=shareable,
        mapping_scope=scope,
        origin_kind="local_pipeline",
    )


def _write_sanitized_job(
    tmp_path: Path,
    *,
    job_id: str,
    text: str,
    needle: str,
    detector_id: str,
) -> tuple[JobStore, EncryptedMappingStore, Pseudonymizer, AuthorizationRecord, MergedDocument]:
    work_root = tmp_path / "work"
    job_dir = work_root / job_id
    store = JobStore(job_dir)
    key_path = tmp_path / "keys" / "mapping.key"
    provider = KeystoreProvider(
        key_file_path=key_path,
        work_dir=job_dir,
        state_db_path=store.state_db_path,
        prefer_keyring=False,
    )
    mapping = EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id=job_id,
        key_provider=provider,
        state_store=store,
    )
    pseudo = Pseudonymizer(
        job_id=job_id,
        reversible=True,
        allow_persistent=True,
        store=mapping,
    )
    sanitized_text = _pseudonymize(needle, pseudo, job_id) if needle else text
    # Preserve the surrounding prose while replacing only the requested needle.
    if needle:
        sanitized_text = text.replace(needle, sanitized_text)
    doc = MergedDocument(
        job_id=job_id,
        title="Sanitized title",
        source_video="opaque_src_001",
        blocks=[
            DocumentBlock(
                block_id="blk_00001",
                block_type=BlockType.PARAGRAPH,
                text=sanitized_text,
            )
        ],
        privacy_view=_view(PrivacyPolicyEngine(_privacy_config())),
    )
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=PrivacyPolicyEngine(_privacy_config()).policy_fingerprint,
    )
    pseudo.persist()
    store.save_merged_document(doc)
    auth = _auth(job_id)
    store.save_privacy_authorization(auth)
    return store, mapping, pseudo, auth, doc


# ---------------------------------------------------------------------------
# 1. reversible pseudonymization -> projection -> gateway -> dual export -> MCP
# ---------------------------------------------------------------------------


def test_full_reversible_privacy_pipeline_dual_view_and_mcp(tmp_path: Path) -> None:
    job_id = "job_p3_full"
    work_root = tmp_path / "work"
    job_dir = work_root / job_id
    store = JobStore(job_dir)
    key_path = tmp_path / "keys" / "mapping.key"
    provider = LocalKeyProvider(
        key_file_path=key_path,
        work_dir=job_dir,
        state_db_path=store.state_db_path,
        prefer_keyring=False,
    )
    mapping = EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id=job_id,
        key_provider=provider,
        state_store=store,
    )
    pseudo = _AugmentedPseudonymizer(
        job_id=job_id,
        reversible=True,
        allow_persistent=True,
        store=mapping,
    )
    source = SourceRef(job_id=job_id, source_id="src_001")
    assert source.source_id == "src_001"

    blocks = [
        DocumentBlock(
            block_id="blk_00001",
            block_type=BlockType.HEADING,
            heading_level=1,
            text=f"Roadmap for Northwind Biotech — {CANARY_EMAIL}",
        ),
        DocumentBlock(
            block_id="blk_00002",
            block_type=BlockType.PARAGRAPH,
            text=(
                f"Dana Whitfield ({CANARY_EMP}) owns project Atlas. "
                "Literal [COMPANY_001] and [[VS_ESC:hello stay literal."
            ),
        ),
        DocumentBlock(
            block_id="blk_00003",
            block_type=BlockType.TABLE,
            table_headers=["Owner", "Email"],
            table_rows=[["Dana Whitfield", CANARY_EMAIL]],
        ),
        DocumentBlock(
            block_id="blk_00004",
            block_type=BlockType.CODE,
            code_language="python",
            text=f"OWNER = '{CANARY_EMP}'\n# [COMPANY_001]\n",
        ),
        DocumentBlock(
            block_id="blk_00005",
            block_type=BlockType.EQUATION,
            equation_display=True,
            text=f"E = mc^2 + {CANARY_EMP}",
        ),
    ]
    config = _privacy_config()
    engine = PrivacyPolicyEngine(config)
    auth = _auth(job_id)

    sanitized_blocks = list(blocks)
    frame_id = "frame_001"
    crop_path = tmp_path / "crop.png"
    png = _png(crop_path)
    artifact = _artifact(engine, frame_id, png, crop_path)
    bbox = NormBBox(x1=0.10, y1=0.20, x2=0.35, y2=0.50)

    projection = build_structured_projection(
        sanitized_blocks,
        job_id=job_id,
        source_id="src_001",
        policy_engine=engine,
        authorization=auth,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        pseudonymizer=pseudo,
        candidate_figure_crops=[FigureCropCandidate(frame_id=frame_id, bbox_norm=bbox)],
        z1_artifacts_by_frame={frame_id: artifact},
        config=config,
    )
    assert projection.decision == PrivacyDecision.ALLOW
    assert len(projection.authorized_crops) == 1

    title = _pseudonymize(
        "Quarterly roadmap — Northwind Biotech",
        pseudo,
        job_id,
    )
    sanitized = MergedDocument(
        job_id=job_id,
        title=title,
        source_video=RAW_VIDEO,
        blocks=list(projection.projected_blocks),
        privacy_view=_view(engine),
    )
    report = validate_cloud_placeholders(sanitized, pseudo.known_placeholders())
    assert report.valid is True
    assert report.unknown_placeholders == ()

    payload = build_structured_outbound_payload(
        projection,
        destination_id="cloud-1",
        model_id="model-x",
        normalized_url="https://api.example.com/v1/chat",
        job_id=job_id,
    )
    validator = PrivacyValidator(engine, config=config)
    validation = validator.validate_candidate_request(
        payload,
        authorization=auth,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    assert validation.decision == PrivacyDecision.ALLOW

    wire_bodies: list[bytes] = []

    def handler(request: Any) -> Any:
        body = request.content
        wire_bodies.append(body)
        assert CANARY_EMAIL.encode() not in body
        assert CANARY_EMP.encode() not in body
        assert b"Dana Whitfield" not in body
        assert b"Northwind Biotech" not in body
        assert b"C:/private" not in body
        from video_scribe.privacy.gateway import build_mock_json_response

        return build_mock_json_response(200, {"choices": [{"message": {"content": "ok"}}]})

    from video_scribe.privacy.gateway import create_mock_sync_transport

    gateway = PrivacyGateway(
        store=store,
        policy_engine=engine,
        keystore=provider,
        config=config,
        dns_resolver=lambda host, port: ("93.184.216.34",),
        inner_transport=create_mock_sync_transport(handler),
    )
    approval = gateway.issue_approval(payload, validation, auth)
    response = gateway.dispatch_sync(payload, approval)
    assert response.status_code == 200
    assert wire_bodies and b"structured_projection" in wire_bodies[0]

    pseudo.persist()
    store.save_merged_document(sanitized)
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=engine.policy_fingerprint,
    )
    store.save_privacy_authorization(auth)

    sanitized_dir = tmp_path / "sanitized_out"
    options = ExportOptions(
        formats=[
            ExportFormat.MARKDOWN,
            ExportFormat.JSON_IR,
            ExportFormat.DOCX,
            ExportFormat.OBSIDIAN,
            ExportFormat.NOTION,
        ],
        prefer_pandoc=False,
    )
    export_document(sanitized, sanitized_dir, options, audience="external_sanitized")

    sanitized_md = next(sanitized_dir.glob("*.md")).read_text(encoding="utf-8")
    assert "privacy_view: sanitized" in sanitized_md
    assert "shareable_external: true" in sanitized_md
    assert CANARY_EMAIL not in sanitized_md
    assert CANARY_EMP not in sanitized_md
    assert "VS_ESC:" in sanitized_md

    sanitized_json = json.loads(
        next(sanitized_dir.glob("*.ir.json")).read_text(encoding="utf-8")
    )
    assert sanitized_json["source_video"].startswith("opaque_")
    assert RAW_VIDEO not in json.dumps(sanitized_json)
    assert sanitized_json["privacy_view"]["view_kind"] == "sanitized"
    assert sanitized_json["privacy_view"]["shareable_external"] is True

    docx_text = "\n".join(
        paragraph.text for paragraph in DocxDocument(next(sanitized_dir.glob("*.docx"))).paragraphs
    )
    assert CANARY_EMAIL not in docx_text
    assert CANARY_EMP not in docx_text

    pdf_html = render_print_html(sanitized, tmp_path / "pdf_html", ExportOptions())
    assert SANITIZED_BANNER in pdf_html
    assert CANARY_EMAIL not in pdf_html

    report_artifact = export_inspection_report(
        sanitized, tmp_path / "inspection", keyframes=()
    )
    report_html = Path(report_artifact.path).read_text(encoding="utf-8")
    assert CANARY_EMAIL not in report_html

    for bundle in sorted(sanitized_dir.glob("*.zip")):
        with zipfile.ZipFile(bundle) as archive:
            names = archive.namelist()
            assert not any(name.endswith("mappings.enc") for name in names)
            joined = "\n".join(
                archive.read(name).decode("utf-8", "ignore") for name in names
            )
            assert CANARY_EMAIL not in joined
            assert CANARY_EMP not in joined
            assert "C:/private" not in joined

    local_dir = tmp_path / "output_local_full"
    restored_doc, export_result, restore_report = export_local_restored_document(
        sanitized,
        local_dir,
        ExportOptions(
            formats=[ExportFormat.MARKDOWN, ExportFormat.JSON_IR, ExportFormat.DOCX],
            prefer_pandoc=False,
        ),
        mapping_store=mapping,
        authorization=auth,
        work_dir=store.work_dir,
        recrop_z0_figures=False,
    )
    assert restore_report.valid is True
    assert export_result.output_dir == str(local_dir)
    assert restored_doc.privacy_view is not None
    assert restored_doc.privacy_view.view_kind == "local_full"
    assert restored_doc.privacy_view.restored is True
    assert restored_doc.privacy_view.shareable_external is False

    local_md = next(local_dir.glob("*.md")).read_text(encoding="utf-8")
    assert "privacy_view: local_full" in local_md
    assert CANARY_EMAIL in local_md
    assert CANARY_EMP in local_md
    assert "[COMPANY_001]" in local_md
    assert "[[VS_ESC:hello" in local_md

    local_docx = DocxDocument(next(local_dir.glob("*.docx")))
    local_docx_text = "\n".join(paragraph.text for paragraph in local_docx.paragraphs)
    for section in local_docx.sections:
        header = section.header.paragraphs[0].text if section.header.paragraphs else ""
        local_docx_text = f"{local_docx_text}\n{header}"
    assert LOCAL_FULL_BANNER in local_docx_text

    local_json = json.loads(next(local_dir.glob("*.ir.json")).read_text(encoding="utf-8"))
    local_text = json.dumps(local_json)
    assert CANARY_EMAIL in local_text
    assert "local_full" in local_text
    assert restored_doc.privacy_view is not None

    state_bytes = store.state_db_path.read_bytes()
    mirror = job_dir / "merged_document.json"
    assert mirror.is_file()
    mirror_text = mirror.read_text(encoding="utf-8")
    for secret in (CANARY_EMAIL, CANARY_EMP, "Dana Whitfield", "Northwind Biotech"):
        assert secret.encode() not in state_bytes
        assert secret not in mirror_text
    assert b"local_full" not in state_bytes
    assert "local_full" not in mirror_text
    assert not any(path.name == "mappings.enc" for path in sanitized_dir.rglob("*"))

    mcp_config = AppConfig().model_copy(update={"privacy": config})
    server = VideoScribeMCPServer(
        config=mcp_config, work_root=work_root, output_root=tmp_path / "pipeline_output"
    )
    resource = server._read_resource(f"videoscribe://jobs/{job_id}/document")
    mcp_text = resource["contents"][0]["text"]
    assert "privacy_view: sanitized" in mcp_text
    assert CANARY_EMAIL not in mcp_text
    assert CANARY_EMP not in mcp_text
    assert "mappings.enc" not in mcp_text
    assert "VS_ESC:" in mcp_text


# ---------------------------------------------------------------------------
# 2. native adapters -> engine -> CLI scan/restore
# ---------------------------------------------------------------------------


def _make_pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "Synthetic quarterly memo"})
    with path.open("wb") as handle:
        writer.write(handle)


def _make_docx(path: Path) -> None:
    document = DocxDocument()
    document.add_heading("Quarterly memo", level=1)
    document.add_paragraph(f"Contact the owner at {CANARY_EMAIL}.")
    document.add_table(rows=2, cols=2)
    document.tables[0].cell(0, 0).text = "Owner"
    document.tables[0].cell(0, 1).text = "Dana Whitfield"
    document.tables[0].cell(1, 0).text = "Employee"
    document.tables[0].cell(1, 1).text = CANARY_EMP
    document.save(path)


def _make_pptx(path: Path) -> None:
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Quarterly review"
    box = slide.shapes.add_textbox(100000, 100000, 3000000, 500000)
    box.text_frame.text = f"Owner: Dana Whitfield ({CANARY_EMP})"
    presentation.save(path)


def test_native_adapters_engine_and_cli_scan_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    pdf_path = tmp_path / "memo.pdf"
    docx_path = tmp_path / "memo.docx"
    pptx_path = tmp_path / "memo.pptx"
    text_path = tmp_path / "notes.txt"
    _make_pdf(pdf_path)
    _make_docx(docx_path)
    _make_pptx(pptx_path)
    text_path.write_text(f"Contact {CANARY_EMAIL}\n", encoding="utf-8")

    config = _privacy_config()
    engine = PrivacyEngine(policy_engine=PrivacyPolicyEngine(config))
    auth = _auth("job_scan_001")
    for path in (pdf_path, docx_path, pptx_path, text_path):
        result = engine.inspect_and_project_document(
            path,
            job_id="job_scan_001",
            source_id="src_scan_001",
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            authorization=auth,
        )
        assert result.source_format in {"pdf", "docx", "pptx", "text"}
        assert result.decision in {
            PrivacyDecision.ALLOW,
            PrivacyDecision.REVIEW,
            PrivacyDecision.LOCAL_ONLY,
        }

    docx_result = inspect_and_project_document(
        docx_path,
        job_id="job_adapter_001",
        source_id="src_adapter_001",
        policy_engine=PrivacyPolicyEngine(config),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=auth,
    )
    joined = "\n".join(block.text for block in docx_result.blocks)
    assert "Dana Whitfield" in joined or CANARY_EMP in joined

    runner = CliRunner()
    scan = runner.invoke(
        cli_app,
        ["privacy", "scan", str(docx_path), "--mode", "standard", "--json"],
    )
    assert scan.exit_code in {0, 10, 11}
    scan_payload = json.loads(scan.stdout)
    assert scan_payload["network_requests"] == 0
    assert scan_payload["decision"] in {"ALLOW", "REVIEW", "LOCAL_ONLY"}

    _store, mapping, _pseudo, restore_auth, sanitized = _write_sanitized_job(
        tmp_path,
        job_id="job_restore_001",
        text=f"Contact {CANARY_EMAIL} for details.",
        needle=CANARY_EMAIL,
        detector_id="email_detector",
    )
    work_root = tmp_path / "work"
    auth_path = tmp_path / "authorization.json"
    auth_path.write_text(
        json.dumps(restore_auth.model_dump(mode="json")), encoding="utf-8"
    )

    monkeypatch.setenv(
        "VIDEO_SCRIBE_PRIVACY_KEY_FILE", str(mapping.key_provider.key_file_path)
    )
    output_dir = tmp_path / "cli_restore_out"
    restore = runner.invoke(
        cli_app,
        [
            "privacy",
            "restore",
            "--job-id",
            "job_restore_001",
            "--authorization",
            str(auth_path),
            "--work-root",
            str(work_root),
            "--output-dir",
            str(output_dir),
            "--format",
            "md",
            "--format",
            "docx",
            "--no-recrop-z0",
            "--json",
        ],
    )
    assert restore.exit_code == 0, (
        restore.stdout,
        restore.stderr,
        restore.exception,
    )
    assert output_dir.is_dir()
    restored = next(output_dir.glob("*.md")).read_text(encoding="utf-8")
    assert CANARY_EMAIL in restored
    assert "privacy_view: local_full" in restored
    restored_docx = DocxDocument(next(output_dir.glob("*.docx")))
    restored_docx_text = "\n".join(p.text for p in restored_docx.paragraphs)
    assert CANARY_EMAIL in restored_docx_text
    assert sanitized.job_id == "job_restore_001"


# ---------------------------------------------------------------------------
# 3. sidecar subtitles + local ASR + batch collection merge
# ---------------------------------------------------------------------------


def test_batch_collection_with_sidecar_subtitles_and_local_asr(tmp_path: Path) -> None:
    job_id = "job_batch_001"
    config = _privacy_config()
    engine = PrivacyPolicyEngine(config)
    pseudo = Pseudonymizer(job_id=job_id, reversible=True)
    auth = _auth(job_id)

    sidecar = tmp_path / "chapter01.srt"
    sidecar.write_text(
        "1\n00:00:00,000 --> 00:00:02,500\n"
        f"Call {CANARY_EMAIL} about the {CANARY_EMP} account.\n",
        encoding="utf-8",
    )
    cues = parse_srt(sidecar.read_text(encoding="utf-8"))
    sidecar_result = sanitize_subtitle_cues(
        cues,
        privacy_config=config,
        job_id=job_id,
        source_id="src_audio_001",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=auth,
        pseudonymizer=pseudo,
    )
    assert sidecar_result.decision == PrivacyDecision.ALLOW
    assert sidecar_result.cues
    sidecar_text = " ".join(cue.text for cue in sidecar_result.cues)
    assert CANARY_EMAIL not in sidecar_text
    assert CANARY_EMP not in sidecar_text

    local_cues = [
        SubtitleCue(
            start_sec=0.0,
            end_sec=2.0,
            text=f"Local ASR heard {CANARY_EMAIL} and {CANARY_EMP}",
        )
    ]
    local_result = sanitize_subtitle_cues(
        local_cues,
        privacy_config=config,
        job_id=job_id,
        source_id="src_audio_002",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=auth,
        pseudonymizer=pseudo,
    )
    assert local_result.decision == PrivacyDecision.ALLOW
    local_text = " ".join(cue.text for cue in local_result.cues)
    assert CANARY_EMAIL not in local_text
    assert CANARY_EMP not in local_text

    def child_doc(blocks: list[DocumentBlock], chapter: str) -> MergedDocument:
        return MergedDocument(
            job_id=f"child_{chapter}",
            title=chapter,
            source_video=f"opaque_{chapter}",
            blocks=blocks,
            warnings=[f"raw file {tmp_path / 'raw' / chapter / 'secret-customer-call.mp4'}"],
            privacy_view=_view(engine, scope="collection:col_001"),
        )

    root = tmp_path / "collection"
    raw_a = root / "raw" / "chapter01" / "secret-customer-call.mp4"
    raw_b = root / "raw" / "chapter02" / "confidential-board-call.mp4"
    item_a = BatchSourceItem(
        index=0,
        item_id="item_001",
        child_job_id="child_a",
        kind="video",
        source_path=raw_a,
        input_paths=[raw_a],
        rel_path="chapter01/secret-customer-call.mp4",
        chapter_title="secret-customer-call",
        source_fingerprint="fp_a",
    )
    item_b = BatchSourceItem(
        index=1,
        item_id="item_002",
        child_job_id="child_b",
        kind="video",
        source_path=raw_b,
        input_paths=[raw_b],
        rel_path="chapter02/confidential-board-call.mp4",
        chapter_title="confidential-board-call",
        source_fingerprint="fp_b",
    )
    entries = [
        CompletedSourceEntry(
            item=item_a,
            child_job_id="child_a",
            document=child_doc(
                [
                    DocumentBlock(
                        block_id="blk_a1",
                        block_type=BlockType.PARAGRAPH,
                        text=sidecar_text,
                    )
                ],
                "chapter01",
            ),
            keyframes=[],
            decisions=[],
            child_assets_dir=None,
        ),
        CompletedSourceEntry(
            item=item_b,
            child_job_id="child_b",
            document=child_doc(
                [
                    DocumentBlock(
                        block_id="blk_b1",
                        block_type=BlockType.PARAGRAPH,
                        text=local_text,
                    )
                ],
                "chapter02",
            ),
            keyframes=[],
            decisions=[],
            child_assets_dir=None,
        ),
    ]

    merged_doc, _keyframes, _decisions, provenance = merge_collection_documents(
        collection_id="col_001",
        title="Board collection",
        root_dir=root,
        entries=entries,
        merged_assets_dir=tmp_path / "merged_assets",
    )
    assert merged_doc.privacy_view is not None
    assert merged_doc.privacy_view.view_kind == "sanitized"
    assert merged_doc.privacy_view.shareable_external is True

    provenance, warnings = sanitize_collection_provenance_and_warnings(
        provenance,
        merged_doc.warnings,
        entries,
        root_dir=root,
    )
    payload = json.dumps(provenance)
    assert "secret-customer-call" not in payload
    assert "confidential-board-call" not in payload
    assert str(root) not in payload
    assert "mappings.enc" not in payload
    for warning in warnings:
        assert "secret-customer-call" not in warning
        assert str(root) not in warning

    provenance_path = tmp_path / "collection_provenance.json"
    provenance_path.write_text(json.dumps(provenance), encoding="utf-8")
    written = json.loads(provenance_path.read_text(encoding="utf-8"))
    assert written["collection_id"] == "col_001"
    assert written["sources"]
    assert all(
        source["source_path"].startswith(("src_", "col_"))
        for source in written["sources"]
    )
    assert "secret-customer-call" not in provenance_path.read_text(encoding="utf-8")
