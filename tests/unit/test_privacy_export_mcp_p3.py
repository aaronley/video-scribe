"""Track 3C unit tests: dual-view export, report metadata, and MCP privacy closure."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from video_scribe.config import AppConfig, PrivacyConfig
from video_scribe.export.knowledge_base import _render_bundle_markdown
from video_scribe.export.markdown import export_json_ir, output_stem
from video_scribe.export.pdf import render_print_html
from video_scribe.export.privacy_export import (
    LOCAL_FULL_BANNER,
    SANITIZED_BANNER,
    export_local_restored_document,
    privacy_view_banner_text,
    validate_export_audience,
)
from video_scribe.export.report_privacy import build_report_privacy_meta
from video_scribe.mcp.server import MCPPrivacyFilter, MCPToolError, VideoScribeMCPServer
from video_scribe.privacy.models import PlaceholderValidationReport, PrivacyPolicyError
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    PrivacyViewMetadata,
)
from video_scribe.schemas.export import ExportOptions, ExportResult
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyMode,
    RequestPurpose,
    SourceClassification,
)
from video_scribe.state.store import JobStore

RAW_SOURCE = "C:/private/recordings/secret-client-meeting.mp4"


def _view(
    view_kind: str = "sanitized",
    *,
    restored: bool = False,
    shareable: bool = True,
    origin: str = "cloud_sanitized",
) -> PrivacyViewMetadata:
    if view_kind != "sanitized" or restored:
        shareable = False
    return PrivacyViewMetadata(
        view_kind=view_kind,
        policy_fingerprint="fp_p3",
        restored=restored,
        shareable_external=shareable,
        mapping_scope="job",
        origin_kind=origin,
    )


def _doc(
    view: PrivacyViewMetadata | None = None,
    *,
    title: str = "",
    blocks: list[DocumentBlock] | None = None,
) -> MergedDocument:
    return MergedDocument(
        job_id="job_p3",
        title=title,
        source_video=RAW_SOURCE,
        blocks=blocks or [],
        privacy_view=view,
    )


def _config() -> AppConfig:
    return AppConfig().model_copy(
        update={"privacy": PrivacyConfig(enabled=True, mode=PrivacyMode.STANDARD)}
    )


def _authorization(
    job_id: str, *, purposes=(RequestPurpose.MCP_RESOURCE_READ,)
) -> AuthorizationRecord:
    now = datetime.now(UTC)
    return AuthorizationRecord(
        authorization_id=f"auth_{job_id}",
        job_id=job_id,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=(MarkCategory.AUDIO_ENTITY,),
        allowed_purposes=purposes,
        allowed_destination_ids=("dest_local",),
        issued_at_utc=(now - timedelta(minutes=1)).isoformat(),
        expires_at_utc=(now + timedelta(hours=1)).isoformat(),
    )


# ---------------------------------------------------------------------------
# audience gate and banner
# ---------------------------------------------------------------------------


def test_validate_export_audience_accepts_local_and_sanitized_shareable() -> None:
    validate_export_audience(_doc(None), audience="local")
    validate_export_audience(_doc(_view()), audience="external_sanitized")


@pytest.mark.parametrize(
    "view",
    [
        None,
        _view("local_full"),
        _view(restored=True),
        _view(shareable=False),
    ],
)
def test_validate_export_audience_rejects_unsafe_external_views(view) -> None:
    with pytest.raises(PrivacyPolicyError):
        validate_export_audience(_doc(view), audience="external_sanitized")


def test_privacy_view_banner_text_variants() -> None:
    assert privacy_view_banner_text(_doc(None)) is None
    assert privacy_view_banner_text(_doc(_view())) == SANITIZED_BANNER
    assert privacy_view_banner_text(_doc(_view("local_full"))) == LOCAL_FULL_BANNER
    assert privacy_view_banner_text(_doc(_view(restored=True))) == LOCAL_FULL_BANNER


# ---------------------------------------------------------------------------
# sanitized rendering: markdown/json/kb/pdf/report
# ---------------------------------------------------------------------------


def test_output_stem_never_uses_raw_video_stem_for_sanitized_view() -> None:
    stem = output_stem(_doc(_view()))
    assert stem.startswith("opaque_")
    assert "secret-client-meeting" not in stem


def test_export_json_ir_sanitizes_source_video(tmp_path: Path) -> None:
    artifact = export_json_ir(_doc(_view()), tmp_path)
    payload = json.loads(Path(artifact.path).read_text(encoding="utf-8"))
    assert payload["source_video"].startswith("opaque_")
    assert "secret-client-meeting" not in payload["source_video"]


def test_knowledge_base_obsidian_frontmatter_has_privacy_metadata(tmp_path: Path) -> None:
    doc = _doc(_view(), blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text="body")])
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    text, _count, _warnings = _render_bundle_markdown(
        doc,
        tmp_path,
        bundle,
        ExportOptions(),
        mermaid_png_map=None,
        include_toc=False,
        obsidian_style=True,
    )
    assert 'privacy_view: "sanitized"' in text
    assert "restored: false" in text
    assert 'source: "opaque_' in text
    assert "secret-client-meeting" not in text


def test_knowledge_base_notion_callout_and_redaction_warning(tmp_path: Path) -> None:
    doc = _doc(
        _view(),
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text="body", redaction_uncertain=True
            )
        ],
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    text, _count, _warnings = _render_bundle_markdown(
        doc,
        tmp_path,
        bundle,
        ExportOptions(),
        mermaid_png_map=None,
        include_toc=False,
        obsidian_style=False,
    )
    assert "Privacy Shield metadata" in text
    assert "privacy_view: sanitized" in text
    assert "redaction_uncertain" in text


def test_pdf_html_renders_banner_and_redaction_warning(tmp_path: Path) -> None:
    doc = _doc(
        _view(),
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text="body", redaction_uncertain=True
            )
        ],
    )
    html = render_print_html(doc, tmp_path, ExportOptions())
    assert SANITIZED_BANNER in html
    assert "Redaction uncertain" in html
    assert "secret-client-meeting" not in html


def test_report_privacy_meta_sanitizes_source_and_exposes_view() -> None:
    meta = build_report_privacy_meta(_doc(_view()), None)
    assert meta["source_video"].startswith("opaque_")
    assert meta["privacy_view"] == {
        "view_kind": "sanitized",
        "restored": False,
        "shareable_external": True,
        "local_restricted": True,
    }
    local_meta = build_report_privacy_meta(_doc(_view("local_full")), None)
    assert local_meta["source_video"] == RAW_SOURCE
    assert local_meta["privacy_view"]["local_restricted"] is True


# ---------------------------------------------------------------------------
# export_local_restored_document
# ---------------------------------------------------------------------------


def test_export_local_restored_rejects_pipeline_output_dir(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    with pytest.raises(PrivacyPolicyError):
        export_local_restored_document(
            _doc(_view()),
            work_dir / "output",
            ExportOptions(),
            authorization=_authorization("job_p3", purposes=(RequestPurpose.BLOCK_REVISION,)),
            work_dir=work_dir,
        )


def test_export_local_restored_stages_recrop_and_never_touches_work_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "work"
    (work_dir / "assets").mkdir(parents=True)
    output_dir = tmp_path / "restored_out"
    validation = PlaceholderValidationReport(
        valid=True,
        unknown_placeholders=[],
        malformed_placeholders=[],
        malformed_escapes=[],
        missing_placeholders=[],
        ambiguous_block_ids=[],
        title_anomalies=[],
    )
    restored = _doc(_view("local_full"), title="Restored title")
    seen: dict[str, object] = {}

    def fake_restore(sanitized_doc, **kwargs):
        seen["restore_kwargs"] = kwargs
        return restored, validation

    def fake_export(doc, target, options, **kwargs):
        seen["export_target"] = Path(target)
        seen["export_assets"] = kwargs.get("source_assets_dir")
        return ExportResult(output_dir=str(target), artifacts=[])

    monkeypatch.setattr(
        "video_scribe.privacy.pseudonymizer.restore_locally", fake_restore
    )
    monkeypatch.setattr("video_scribe.export.export_document", fake_export)

    restored_doc, result, report = export_local_restored_document(
        _doc(_view()),
        output_dir,
        ExportOptions(),
        authorization=_authorization(
            "job_p3", purposes=(RequestPurpose.BLOCK_REVISION,)
        ),
        work_dir=work_dir,
        recrop_z0_figures=True,
    )
    assert restored_doc is restored
    assert report is validation
    assert result.output_dir == str(output_dir)
    assert Path(str(seen["export_assets"])).name.startswith("vs_restore_")
    assert str(seen["export_assets"]) != str(work_dir / "assets")
    assert not (work_dir / "output").exists()


# ---------------------------------------------------------------------------
# MCP privacy filter / resource closure
# ---------------------------------------------------------------------------


def _private_job(tmp_path: Path, job_id: str = "job_mcp") -> tuple[JobStore, Path]:
    job_dir = tmp_path / job_id
    store = JobStore(job_dir)
    (job_dir / "privacy").mkdir(parents=True, exist_ok=True)
    return store, job_dir


def test_mcp_job_is_private_detects_batch_child_privacy(tmp_path: Path) -> None:
    work_root = tmp_path
    batch_dir = work_root / "batch_1"
    child_dir = batch_dir / "items" / "child_1"
    (child_dir / "privacy").mkdir(parents=True)
    privacy_filter = MCPPrivacyFilter(
        config=_config(), work_root=work_root, output_root=tmp_path / "output"
    )
    assert privacy_filter.job_is_private("batch_1") is True


def test_mcp_resource_gate_uses_strict_state_allowlist(tmp_path: Path) -> None:
    job_id = "job_gate"
    store, _job_dir = _private_job(tmp_path, job_id)
    config = _config()
    fingerprint = PrivacyPolicyEngine(config.privacy).policy_fingerprint
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="LOCAL_ONLY",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
    )
    privacy_filter = MCPPrivacyFilter(
        config=config, work_root=tmp_path, output_root=tmp_path / "output"
    )
    assert privacy_filter._resource_gate_error(job_id) is not None

    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
    )
    gate = privacy_filter._resource_gate_error(job_id)
    assert gate is not None and "authorization" in gate.lower()

    store.save_privacy_authorization(_authorization(job_id))
    assert privacy_filter._resource_gate_error(job_id) is None


def test_mcp_resource_gate_rejects_untrusted_external_import(tmp_path: Path) -> None:
    job_id = "job_untrusted"
    store, _job_dir = _private_job(tmp_path, job_id)
    config = _config()
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=PrivacyPolicyEngine(config.privacy).policy_fingerprint,
    )
    store.save_privacy_authorization(_authorization(job_id))
    store.save_merged_document(_doc(_view(origin="untrusted_external_import")))
    privacy_filter = MCPPrivacyFilter(
        config=config, work_root=tmp_path, output_root=tmp_path / "output"
    )
    gate = privacy_filter._resource_gate_error(job_id)
    assert gate is not None and "UNTRUSTED_EXTERNAL_IMPORT" in gate


def test_mcp_list_resources_hides_private_document_uri(tmp_path: Path) -> None:
    job_id = "job_list"
    store, _job_dir = _private_job(tmp_path, job_id)
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="LOCAL_ONLY",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=PrivacyPolicyEngine(_config().privacy).policy_fingerprint,
    )
    server = VideoScribeMCPServer(
        config=_config(), work_root=tmp_path, output_root=tmp_path / "output"
    )
    uris = [resource["uri"] for resource in server._list_resources()]
    assert not any(uri.endswith(f"{job_id}/document") for uri in uris)
    assert not any(uri.endswith(f"{job_id}/provenance") for uri in uris)


def test_mcp_read_private_document_blocks_when_gate_fails(tmp_path: Path) -> None:
    job_id = "job_read_blocked"
    store, _job_dir = _private_job(tmp_path, job_id)
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="REVIEW_REQUIRED",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=PrivacyPolicyEngine(_config().privacy).policy_fingerprint,
    )
    server = VideoScribeMCPServer(
        config=_config(), work_root=tmp_path, output_root=tmp_path / "output"
    )
    with pytest.raises(MCPToolError):
        server._read_resource(f"videoscribe://jobs/{job_id}/document")


def test_mcp_read_private_document_returns_sanitized_render(tmp_path: Path) -> None:
    job_id = "job_read_ok"
    store, _job_dir = _private_job(tmp_path, job_id)
    config = _config()
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=PrivacyPolicyEngine(config.privacy).policy_fingerprint,
    )
    store.save_privacy_authorization(_authorization(job_id))
    store.save_merged_document(
        _doc(
            _view(),
            title="Sanitized title",
            blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text="safe body")],
        )
    )
    server = VideoScribeMCPServer(
        config=config, work_root=tmp_path, output_root=tmp_path / "output"
    )
    resource = server._read_resource(f"videoscribe://jobs/{job_id}/document")
    contents = resource["contents"][0]
    assert "safe body" in contents["text"]
    assert "secret-client-meeting" not in contents["text"]
