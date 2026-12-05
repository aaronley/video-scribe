"""H7-C complex objects, ASR projection, and processing-profile entry-point guards."""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import click
import pytest
import typer
from typer.testing import CliRunner

from video_scribe.cli import app as cli_app
from video_scribe.cli_privacy import EXIT_LOCAL_ONLY, resolve_cli_privacy_config
from video_scribe.config import (
    AppConfig,
    PrivacyConfig,
    RecognitionConfig,
    _clamp_non_media_profile_flags,
)
from video_scribe.mcp.server import (
    MCPToolError,
    VideoScribeMCPServer,
    _normalize_processing_profile,
)
from video_scribe.pipeline_import_export import _apply_import_privacy
from video_scribe.pipeline_revision import _prepare_revision_privacy
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.models import PrivacyPolicyError
from video_scribe.privacy.policy import (
    PrivacyPolicyEngine,
    resolve_effective_job_privacy_config,
)
from video_scribe.privacy.projection import (
    build_h7_asr_projection,
    build_h7_task_projection,
    compute_baseline_block_digest,
)
from video_scribe.privacy.subtitle_privacy import (
    LocalAudioSanitizationResult,
    SubtitleSanitizationResult,
)
from video_scribe.privacy.task_merge import merge_structured_task_result
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.recognition.openai_vlm import (
    SyncOpenAIBoundaryArbiter,
    check_vlm_endpoint,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    NormBBox,
)
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    PrivacyDecision,
    PrivacyMode,
    ProcessingProfile,
    ProposedBlockChange,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    StructuredTaskResult,
    SupportStatus,
    TaskKind,
    TaskUncertaintyItem,
)
from video_scribe.state.store import JobStore
from video_scribe.web import privacy_governance_views, privacy_views, settings_store
from video_scribe.web.job_execution import (
    build_extract_from_scan_options,
    build_job_config,
)
from video_scribe.web.job_models import parse_common_job_options

NOW = datetime.now(UTC)
PUBLIC_IP = "93.184.216.34"
JOB_ID = "job1"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _iso(delta: timedelta) -> str:
    return (NOW + delta).isoformat(timespec="seconds")


def _destination(purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH) -> ApprovedDestination:
    return ApprovedDestination(
        destination_id="cloud1",
        trust_class=DestinationTrustClass.APPROVED_CLOUD,
        scheme="https",
        host="api.example.com",
        path_prefix="/v1",
        allowed_models=("gpt-x",),
        allowed_purposes=(purpose,),
        require_tls=True,
    )


def _config(
    processing_profile: ProcessingProfile = ProcessingProfile.STRUCTURED_ONLY,
    *,
    purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
) -> PrivacyConfig:
    return PrivacyConfig.strict_default().model_copy(
        update={
            "approved_destinations": [_destination(purpose)],
            "processing_profile": processing_profile,
        }
    )


def _auth(*purposes: RequestPurpose) -> AuthorizationRecord:
    return AuthorizationRecord(
        authorization_id="auth1",
        job_id=JOB_ID,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=(
            MarkCategory.TEXT_ENTITY,
            MarkCategory.AUDIO_ENTITY,
            MarkCategory.SECRET_BODY,
            MarkCategory.CODE_ID,
        ),
        allowed_purposes=purposes or (RequestPurpose.RECOGNIZE_BATCH,),
        allowed_destination_ids=("cloud1",),
        issued_at_utc=_iso(timedelta(minutes=-1)),
        expires_at_utc=_iso(timedelta(hours=1)),
    )


def _resolver(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def _common_kwargs(
    task_kind: TaskKind,
    *,
    processing_profile: ProcessingProfile = ProcessingProfile.STRUCTURED_ONLY,
    purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH,
) -> dict[str, object]:
    return {
        "processing_profile": processing_profile,
        "task_kind": task_kind,
        "job_id": JOB_ID,
        "task_id": "task-1",
        "model_id": "gpt-x",
        "destination_id": "cloud1",
        "source_authorization_ref": "auth1",
        "source_classification": SourceClassification.INTERNAL_AUTHORIZED,
        "h6_decision_floor": PrivacyDecision.ALLOW,
        "policy_fingerprint": "a" * 64,
        "validator_profile": "privacy-validator/v1",
        "expiry_utc": _iso(timedelta(hours=1)),
        "purpose": purpose,
    }


def _project(blocks: list[DocumentBlock], task_kind: TaskKind, **overrides):
    kwargs = _common_kwargs(task_kind)
    kwargs.update(overrides)
    return build_h7_task_projection(blocks, **kwargs)


def _task_result(
    task_kind: TaskKind,
    change_kind: str,
    block: DocumentBlock,
    *,
    text: str,
    model_derived: bool = True,
    uncertainties: tuple[TaskUncertaintyItem, ...] = (),
) -> StructuredTaskResult:
    return StructuredTaskResult(
        task_id="task-1",
        task_kind=task_kind,
        proposed_changes=(
            ProposedBlockChange(
                target_block_id=block.block_id,
                expected_baseline_sha256=compute_baseline_block_digest(block),
                change_kind=change_kind,
                proposed_text=text,
                is_model_derived=model_derived,
                rationale="model annotation",
            ),
        ),
        uncertainties=uncertainties,
    )


# ---------------------------------------------------------------- equations


def test_equation_projection_carries_symbols_and_counts_them() -> None:
    block = DocumentBlock(block_id="e1", block_type=BlockType.EQUATION, text="E = mc^2")
    bundle = _project(
        [block],
        TaskKind.EQUATION_EXPLAIN,
        symbol_definitions_by_block={"e1": {"E": "energy", "m": "mass"}},
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.content is not None
    projected = bundle.content.blocks[0]
    assert projected.symbol_definitions == {"E": "energy", "m": "mass"}
    assert "e1:equation" in bundle.plan.permitted_field_refs
    assert "energy" in bundle.wire_body_bytes.decode("utf-8")
    assert b"symbol_definitions" in bundle.wire_body_bytes


def test_equation_symbol_secret_fails_closed_without_wire_body() -> None:
    block = DocumentBlock(block_id="e1", block_type=BlockType.EQUATION, text="E = mc^2")
    bundle = _project(
        [block],
        TaskKind.EQUATION_EXPLAIN,
        symbol_definitions_by_block={
            "e1": {"K": "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"}
        },
        privacy_config=PrivacyConfig.strict_default(),
    )
    assert bundle.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in bundle.reason_codes
    assert bundle.wire_body_bytes == b""
    assert b"sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345" not in bundle.wire_body_bytes


def test_equation_and_summary_merges_are_annotation_only() -> None:
    equation = DocumentBlock(block_id="e1", block_type=BlockType.EQUATION, text="E = mc^2")
    bundle = _project(
        [equation],
        TaskKind.EQUATION_EXPLAIN,
        symbol_definitions_by_block={"e1": {"E": "energy"}},
    )
    assert bundle.decision == PrivacyDecision.ALLOW and bundle.plan is not None
    result = _task_result(
        TaskKind.EQUATION_EXPLAIN,
        "equation_explanation",
        equation,
        text="Energy equals mass times c squared.",
        uncertainties=(
            TaskUncertaintyItem(block_id="e1", reason="symbol E is not defined"),
        ),
    )
    report = merge_structured_task_result([equation], bundle.plan, result)
    assert report.decision == PrivacyDecision.ALLOW
    assert report.merged_blocks == (equation,)
    assert len(report.model_derived_annotations) == 1
    assert report.uncertainties == result.uncertainties

    paragraph = DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body")
    summary_bundle = _project(
        [paragraph], TaskKind.SUMMARIZE_TRANSLATE, target_language="zh-CN"
    )
    assert summary_bundle.plan is not None
    summary = _task_result(
        TaskKind.SUMMARIZE_TRANSLATE,
        "summary_or_translation",
        paragraph,
        text="摘要",
    )
    summary_report = merge_structured_task_result(
        [paragraph], summary_bundle.plan, summary
    )
    assert summary_report.merged_blocks == (paragraph,)
    assert len(summary_report.model_derived_annotations) == 1


def test_equation_merge_rejects_non_model_derived_proposals() -> None:
    equation = DocumentBlock(block_id="e1", block_type=BlockType.EQUATION, text="E = mc^2")
    bundle = _project([equation], TaskKind.EQUATION_EXPLAIN)
    assert bundle.plan is not None
    # Bypass schema construction so the defensive merge-time check is exercised.
    forged = ProposedBlockChange.model_construct(
        target_block_id="e1",
        expected_baseline_sha256=compute_baseline_block_digest(equation),
        change_kind="equation_explanation",
        proposed_text="Not an annotation",
        proposed_heading_level=None,
        proposed_table_headers=None,
        proposed_table_rows=None,
        is_model_derived=False,
        rationale="model annotation",
    )
    result = StructuredTaskResult.model_construct(
        task_id="task-1",
        task_kind=TaskKind.EQUATION_EXPLAIN,
        proposed_changes=(forged,),
        uncertainties=(),
    )
    report = merge_structured_task_result([equation], bundle.plan, result)
    assert report.merged_blocks == (equation,)
    assert report.rejected_changes
    assert report.rejected_changes[0].reason == "model_derived_required"


# ------------------------------------------------------- summarize/translate


def test_summarize_translate_excludes_neighbors_and_figures() -> None:
    blocks = [
        DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="Body"),
        DocumentBlock(block_id="h1", block_type=BlockType.HEADING, text="Title"),
        DocumentBlock(
            block_id="f1",
            block_type=BlockType.FIGURE,
            figure_asset_path="C:/secret/figure.png",
        ),
    ]
    bundle = _project(
        blocks,
        TaskKind.SUMMARIZE_TRANSLATE,
        target_block_ids=["p1", "f1"],
        context_neighbor_ids=["h1"],
        target_language="zh-CN",
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.content is not None
    assert [block.block_id for block in bundle.content.blocks] == ["p1"]
    assert bundle.content.target_language == "zh-CN"
    excluded = {
        (ref.ref_id, ref.field_name, ref.reason_code)
        for ref in bundle.excluded_refs_and_reasons
    }
    assert ("h1", "block", ReasonCode.PAYLOAD_MISMATCH) in excluded
    assert ("f1", "block", ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE) in excluded
    assert b"figure.png" not in bundle.wire_body_bytes
    assert b"zh-CN" in bundle.wire_body_bytes


# --------------------------------------------------------------- chart data


def test_chart_rebuild_parses_mermaid_and_strips_visual_fields() -> None:
    block = DocumentBlock(
        block_id="f1",
        block_type=BlockType.FIGURE,
        mermaid_code='flowchart TD\n  A["Start"] --> B["End"]\n  B -->|next| C(Finish)',
        figure_asset_path="C:/secret/chart.png",
        figure_frame_id="frame-9",
        figure_bbox=NormBBox(x1=0.0, y1=0.0, x2=1.0, y2=1.0),
    )
    bundle = _project([block], TaskKind.CHART_REBUILD)
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.content is not None
    projected = bundle.content.blocks[0]
    assert projected.chart_nodes == ("Start", "End", "Finish")
    assert projected.chart_edges == (("Start", "", "End"), ("End", "next", "Finish"))
    assert "f1:chart" in bundle.plan.permitted_field_refs
    excluded = {
        (ref.ref_id, ref.field_name, ref.reason_code)
        for ref in bundle.excluded_refs_and_reasons
    }
    assert ("f1", "figure_asset_path", ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE) in excluded
    assert ("f1", "figure_frame_id", ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE) in excluded
    assert ("f1", "figure_bbox", ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE) in excluded
    body = bundle.wire_body_bytes
    assert b"chart.png" not in body and b"frame-9" not in body
    assert b"data:image" not in body and b"image_url" not in body.lower()


def test_chart_rebuild_structured_override_wins_over_mermaid() -> None:
    block = DocumentBlock(
        block_id="f1",
        block_type=BlockType.FIGURE,
        mermaid_code='flowchart TD\n  A["Ignored"] --> B["Ignored"]',
    )
    bundle = _project(
        [block],
        TaskKind.CHART_REBUILD,
        chart_structures_by_block={
            "f1": {
                "chart_nodes": ("Revenue", "Cost"),
                "chart_edges": (("Revenue", "minus", "Cost"),),
                "chart_series_labels": ("2025",),
            }
        },
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.content is not None
    projected = bundle.content.blocks[0]
    assert projected.chart_nodes == ("Revenue", "Cost")
    assert projected.chart_edges == (("Revenue", "minus", "Cost"),)
    assert projected.chart_series_labels == ("2025",)
    assert b"Ignored" not in bundle.wire_body_bytes


def test_unparseable_raster_chart_fails_closed_without_fabricated_nodes() -> None:
    block = DocumentBlock(
        block_id="f1",
        block_type=BlockType.FIGURE,
        figure_asset_path="C:/secret/raster.png",
        figure_frame_id="frame-3",
    )
    bundle = _project([block], TaskKind.CHART_REBUILD)
    assert bundle.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.UNSUPPORTED_FORMAT in bundle.reason_codes
    assert ReasonCode.CONTENT_LOSS in bundle.reason_codes
    assert bundle.content is None
    assert bundle.wire_body_bytes == b""
    excluded = {
        (ref.ref_id, ref.field_name, ref.reason_code)
        for ref in bundle.excluded_refs_and_reasons
    }
    assert ("f1", "chart", ReasonCode.UNSUPPORTED_FORMAT) in excluded
    assert ("f1", "figure_asset_path", ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE) in excluded


# ------------------------------------------------------------------- ASR


def test_asr_projection_rejects_unavailable_local_asr() -> None:
    inner = SubtitleSanitizationResult(
        decision=PrivacyDecision.ALLOW,
        reason_codes=(),
        cues=({"start_sec": 1.0, "end_sec": 2.0, "text": "hello"},),
        findings=(),
        redacted_count=0,
    )
    bundle = build_h7_asr_projection(
        audio_result=LocalAudioSanitizationResult(
            result=inner, support_status=SupportStatus.UNAVAILABLE
        ),
        privacy_config=PrivacyConfig.strict_default(),
        **_common_kwargs(TaskKind.SUMMARIZE_TRANSLATE, purpose=RequestPurpose.AUDIO_ASR),
    )
    assert bundle.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.DETECTOR_UNAVAILABLE in bundle.reason_codes
    assert bundle.wire_body_bytes == b""


def test_asr_projection_keeps_timestamps_local_and_uploads_no_audio() -> None:
    bundle = build_h7_asr_projection(
        cues=[{"start_sec": 12.5, "end_sec": 14.5, "text": "Hello world"}],
        privacy_config=PrivacyConfig.strict_default(),
        authorization=_auth(RequestPurpose.AUDIO_ASR),
        **_common_kwargs(TaskKind.SUMMARIZE_TRANSLATE, purpose=RequestPurpose.AUDIO_ASR),
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    assert bundle.content is not None
    assert bundle.content.blocks[0].block_id == "asr_0000"
    assert bundle.content.blocks[0].text == "Hello world"
    body = bundle.wire_body_bytes
    assert b"12.5" not in body and b"14.5" not in body
    assert b"audio" not in body.lower() and b"data:" not in body
    assert b"similarity" not in body


def test_asr_projection_pseudonymizes_entities_before_wire() -> None:
    bundle = build_h7_asr_projection(
        cues=[
            {
                "start_sec": 1.0,
                "end_sec": 2.0,
                "text": "Contact alice@example.com now",
            }
        ],
        privacy_config=PrivacyConfig.strict_default(),
        authorization=_auth(RequestPurpose.AUDIO_ASR),
        **_common_kwargs(TaskKind.SUMMARIZE_TRANSLATE, purpose=RequestPurpose.AUDIO_ASR),
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    assert b"alice@example.com" not in bundle.wire_body_bytes
    assert bundle.content is not None


def test_asr_projection_blocks_cross_page_split_credentials() -> None:
    bundle = build_h7_asr_projection(
        cues=[
            {
                "start_sec": 1.0,
                "end_sec": 2.0,
                "text": "the key is sk-ABCDEFGHIJKLMNOPQRST",
            },
            {"start_sec": 3.0, "end_sec": 4.0, "text": "UVWXYZ012345 done"},
        ],
        privacy_config=PrivacyConfig.strict_default(),
        authorization=_auth(RequestPurpose.AUDIO_ASR),
        **_common_kwargs(TaskKind.SUMMARIZE_TRANSLATE, purpose=RequestPurpose.AUDIO_ASR),
    )
    assert bundle.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in bundle.reason_codes
    assert bundle.wire_body_bytes == b""


# ---------------------------------------------------------- CLI entrypoints


def test_cli_privacy_profile_tightens_and_rejects_invalid() -> None:
    config = resolve_cli_privacy_config(AppConfig(), processing_profile="structured_only")
    assert config.enabled
    assert config.effective_processing_profile == ProcessingProfile.STRUCTURED_ONLY
    assert config.allow_original_upload is False
    assert config.allow_raw_audio_upload is False

    locked = PrivacyConfig.strict_default().model_copy(
        update={"processing_profile": ProcessingProfile.LOCAL_ONLY}
    )
    downgraded = resolve_cli_privacy_config(
        AppConfig().model_copy(update={"privacy": locked}),
        processing_profile="sanitized_media",
    )
    assert downgraded.effective_processing_profile == ProcessingProfile.LOCAL_ONLY

    with pytest.raises(ValueError):
        resolve_cli_privacy_config(AppConfig(), processing_profile="chaos")


def test_cli_export_and_report_close_f13_privacy_options() -> None:
    runner = CliRunner()
    root_cmd = typer.main.get_command(cli_app)
    assert isinstance(root_cmd, click.Group)
    for command in ("export", "report"):
        result = runner.invoke(
            cli_app,
            [command, "--help"],
            env={
                "TERMINAL_WIDTH": "240",
                "COLUMNS": "240",
                "NO_COLOR": "1",
                "TERM": "dumb",
            },
        )
        assert result.exit_code == 0
        subcommand = root_cmd.commands[command]
        option_flags = {opt for param in subcommand.params for opt in param.opts}
        assert "--privacy-mode" in option_flags
        assert "--privacy-policy" in option_flags
        assert "--processing-profile" in option_flags


# ---------------------------------------------------------- web entrypoints


def test_web_privacy_views_profile_payload_and_no_downgrade() -> None:
    config = PrivacyConfig.strict_default().model_copy(
        update={"processing_profile": ProcessingProfile.LOCAL_ONLY}
    )
    kept = privacy_views._apply_processing_profile(config, "sanitized_media")
    assert kept.effective_processing_profile == ProcessingProfile.LOCAL_ONLY

    tightened = privacy_views._apply_processing_profile(
        PrivacyConfig.strict_default(), "task_minimal"
    )
    assert tightened.effective_processing_profile == ProcessingProfile.TASK_MINIMAL
    assert tightened.allow_original_upload is False
    payload = privacy_views._profile_payload(tightened)
    assert payload["processing_profile"] == "task_minimal"
    assert payload["effective_processing_profile"] == "task_minimal"
    assert payload["zero_media_required"] is True

    with pytest.raises(ValueError):
        privacy_views._apply_processing_profile(
            PrivacyConfig.strict_default(), "not-a-profile"
        )


def test_web_governance_accepts_profile_override_and_reports_lock() -> None:
    assert "processing_profile" in privacy_governance_views.SAFE_POLICY_OVERRIDE_KEYS
    fields = privacy_governance_views.build_org_policy_fields()
    assert "org_locked_processing_profile" in fields


def test_job_execution_build_job_config_enforces_profile() -> None:
    config = build_job_config(AppConfig(), {"processing_profile": "task_minimal"})
    assert config.privacy.enabled
    assert config.privacy.effective_processing_profile == ProcessingProfile.TASK_MINIMAL
    assert config.privacy.allow_original_upload is False
    assert config.privacy.allow_raw_audio_upload is False

    with pytest.raises(ValueError):
        build_job_config(AppConfig(), {"processing_profile": "sideways"})


# ---------------------------------------------------------- MCP entrypoints


def test_mcp_check_vlm_local_only_makes_no_network_calls(tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    server = VideoScribeMCPServer(
        config=AppConfig(),
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
        vlm_checker=lambda **kwargs: calls.append(kwargs),
    )
    result = server._tool_check_vlm({"processing_profile": "local_only"})
    assert result["ok"] is False
    assert result["error"] == "LOCAL_ONLY"
    assert result["reachable"] is False
    assert calls == []

    assert _normalize_processing_profile("structured_only") == ProcessingProfile.STRUCTURED_ONLY
    with pytest.raises(MCPToolError):
        _normalize_processing_profile("invalid-profile")


def test_mcp_private_document_scan_uses_configured_canaries() -> None:
    source = inspect.getsource(VideoScribeMCPServer._read_private_document_resource)
    assert "_canaries(())" not in source
    assert "_known_secrets()" in source

    engine = PrivacyPolicyEngine(PrivacyConfig.strict_default())
    validator = PrivacyValidator(engine)
    events: list[tuple[PrivacyDecision, ReasonCode]] = []
    validator._scan_text(
        "project PROJECT_ZEPHYR launch code",
        validator._canaries(("PROJECT_ZEPHYR",)),
        lambda decision, code, *_: events.append((decision, code)),
    )
    assert events == [(PrivacyDecision.BLOCK, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)]


# ------------------------------------------------------- import/export


def test_import_privacy_persists_processing_profile(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "job")
    config = _config(ProcessingProfile.STRUCTURED_ONLY)
    host = SimpleNamespace(config=AppConfig().model_copy(update={"privacy": config}))
    manifest = SimpleNamespace(job_id=JOB_ID)
    document = MergedDocument(job_id=JOB_ID, source_video="video.mp4")
    batches = [
        BatchRecognitionResult(
            batch_id="b0",
            batch_index=0,
            blocks=[
                DocumentBlock(block_id="p1", block_type=BlockType.PARAGRAPH, text="hello"),
                DocumentBlock(
                    block_id="p2",
                    block_type=BlockType.PARAGRAPH,
                    text="password: hunter2secret",
                ),
            ],
        )
    ]
    updated = _apply_import_privacy(host, store, manifest, batches, document)
    record = store.load_privacy_job(JOB_ID)
    assert record is not None
    assert record["policy_snapshot"]["processing_profile"] == "structured_only"
    assert updated.privacy_view is not None
    assert updated.privacy_view.origin_kind == "untrusted_external_import"


# ------------------------------------------------------------ revision


@pytest.mark.parametrize(
    ("profile", "reasons"),
    [
        (ProcessingProfile.LOCAL_ONLY, (ReasonCode.OFFLINE_MODE,)),
        (
            ProcessingProfile.STRUCTURED_ONLY,
            (ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE, ReasonCode.PROFILE_DOWNGRADE_FORBIDDEN),
        ),
        (
            ProcessingProfile.TASK_MINIMAL,
            (ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE, ReasonCode.PROFILE_DOWNGRADE_FORBIDDEN),
        ),
    ],
)
def test_revision_without_reviser_fails_closed_for_bcd_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: ProcessingProfile,
    reasons: tuple[ReasonCode, ...],
) -> None:
    config = PrivacyConfig.strict_default().model_copy(
        update={"processing_profile": profile}
    )
    monkeypatch.setattr(
        "video_scribe.privacy.policy.resolve_effective_job_privacy_config",
        lambda store, job_id, configured: config,
    )
    host = SimpleNamespace(config=AppConfig().model_copy(update={"privacy": config}))
    with pytest.raises(PrivacyPolicyError) as excinfo:
        _prepare_revision_privacy(
            host,
            store=JobStore(tmp_path / "job"),
            manifest=SimpleNamespace(job_id=JOB_ID),
            document=None,  # type: ignore[arg-type]
            keyframes=[],
            plan=None,  # type: ignore[arg-type]
            reviser=None,
            privacy_config=config,
            privacy_gateway=None,
            privacy_authorization=None,
            cancel_token=None,
            allow_untrusted_external_revision=False,
        )
    error = excinfo.value
    assert error.decision == PrivacyDecision.LOCAL_ONLY
    assert error.reason_codes == reasons


# -------------------------------------------------------- boundary arbiter


def _arbiter_config() -> SimpleNamespace:
    return SimpleNamespace(
        api_key="sk-test-key",
        base_url="https://api.example.com/v1",
        model="gpt-x",
        stitch_model="",
        max_retries=0,
        max_tokens=1024,
        request_timeout_sec=30.0,
        temperature=0.0,
    )


def _blocks() -> tuple[list[DocumentBlock], list[DocumentBlock]]:
    left = [DocumentBlock(block_id="l1", block_type=BlockType.PARAGRAPH, text="left")]
    right = [DocumentBlock(block_id="r1", block_type=BlockType.PARAGRAPH, text="right")]
    return left, right


def test_boundary_arbiter_local_only_blocks_without_http(tmp_path: Path) -> None:
    engine = PrivacyPolicyEngine(_config(ProcessingProfile.LOCAL_ONLY))
    gateway = PrivacyGateway(
        store=JobStore(tmp_path / "job"), policy_engine=engine, dns_resolver=_resolver
    )
    arbiter = SyncOpenAIBoundaryArbiter(
        _arbiter_config(),  # type: ignore[arg-type]
        privacy_gateway=gateway,
        privacy_authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    left, right = _blocks()
    with pytest.raises(PrivacyPolicyError) as excinfo:
        arbiter(left, right)
    assert excinfo.value.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.OFFLINE_MODE in excinfo.value.reason_codes


def test_boundary_arbiter_structured_only_uses_h7_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = PrivacyPolicyEngine(_config(ProcessingProfile.STRUCTURED_ONLY))
    gateway = PrivacyGateway(
        store=JobStore(tmp_path / "job"), policy_engine=engine, dns_resolver=_resolver
    )
    arbiter = SyncOpenAIBoundaryArbiter(
        _arbiter_config(),  # type: ignore[arg-type]
        privacy_gateway=gateway,
        privacy_authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    captured: dict[str, object] = {}

    def fake_post(payload: dict[str, object], **kwargs: object) -> dict[str, object]:
        captured["payload"] = payload
        captured["kwargs"] = kwargs
        messages = payload["messages"]
        assert isinstance(messages, list)
        task_content = json.loads(messages[1]["content"])
        baseline = DocumentBlock(
            block_id="l1", block_type=BlockType.PARAGRAPH, text="left"
        )
        response = {
            "schema_version": "h7.result.v1",
            "task_id": task_content["task_id"],
            "task_kind": task_content["task_kind"],
            "proposed_changes": [
                {
                    "target_block_id": "l1",
                    "expected_baseline_sha256": compute_baseline_block_digest(baseline),
                    "change_kind": "layout_normalize",
                    "proposed_text": "merged",
                    "is_model_derived": False,
                    "rationale": "join boundary paragraphs",
                }
            ],
            "uncertainties": [],
        }
        return {
            "choices": [
                {"message": {"content": json.dumps(response)}}
            ]
        }

    monkeypatch.setattr(arbiter, "_post_privacy", fake_post)
    left, right = _blocks()
    merged, detail = arbiter(left, right)
    payload = captured["payload"]
    assert isinstance(payload, dict)
    assert "left_tail" not in json.dumps(payload)
    messages = payload["messages"]
    assert isinstance(messages, list)
    task_content = json.loads(messages[1]["content"])
    assert task_content["schema_version"] == "h7.task.v1"
    assert task_content["task_kind"] == "layout_polish"
    assert [block["block_id"] for block in task_content["blocks"]] == ["l1", "r1"]
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["processing_profile"] == ProcessingProfile.STRUCTURED_ONLY
    assert "l1:text" in kwargs["permitted_field_refs"]
    assert [block.text for block in merged] == ["merged", "right"]
    assert detail == "boundary merged by arbiter"


def test_boundary_arbiter_org_lock_failure_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = PrivacyPolicyEngine(_config(ProcessingProfile.STRUCTURED_ONLY))
    gateway = PrivacyGateway(
        store=JobStore(tmp_path / "job"), policy_engine=engine, dns_resolver=_resolver
    )
    arbiter = SyncOpenAIBoundaryArbiter(
        _arbiter_config(),  # type: ignore[arg-type]
        privacy_gateway=gateway,
        privacy_authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    monkeypatch.setattr(
        "video_scribe.privacy.governance.load_active_org_policy_with_status",
        lambda: (None, SimpleNamespace(locked=False, locked_failure=True)),
    )
    left, right = _blocks()
    with pytest.raises(PrivacyPolicyError) as excinfo:
        arbiter(left, right)
    assert excinfo.value.reason_codes == (ReasonCode.OFFLINE_MODE,)
    assert excinfo.value.decision == PrivacyDecision.LOCAL_ONLY


def test_offline_mode_blocks_arbiter(tmp_path: Path) -> None:
    config = _config(ProcessingProfile.STRUCTURED_ONLY).model_copy(
        update={"mode": PrivacyMode.OFFLINE}
    )
    engine = PrivacyPolicyEngine(config)
    gateway = PrivacyGateway(
        store=JobStore(tmp_path / "job"), policy_engine=engine, dns_resolver=_resolver
    )
    arbiter = SyncOpenAIBoundaryArbiter(
        _arbiter_config(),  # type: ignore[arg-type]
        privacy_gateway=gateway,
        privacy_authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    left, right = _blocks()
    with pytest.raises(PrivacyPolicyError) as excinfo:
        arbiter(left, right)
    assert excinfo.value.decision == PrivacyDecision.LOCAL_ONLY


# ---------------------------------------------------------- M2 red lines


def test_m2_guarded_files_stay_within_line_limits() -> None:
    limits = {
        "src/video_scribe/web/job_manager.py": 900,
        "src/video_scribe/web/job_store_views.py": 900,
        "src/video_scribe/web/job_execution.py": 900,
        "src/video_scribe/web/job_models.py": 900,
        "src/video_scribe/pipeline_import_export.py": 900,
        "src/video_scribe/pipeline_revision.py": 900,
    }
    for relative, limit in limits.items():
        lines = len((REPO_ROOT / relative).read_text(encoding="utf-8").splitlines())
        assert lines <= limit, f"{relative} has {lines} lines (limit {limit})"
    server_lines = len(
        (REPO_ROOT / "src/video_scribe/web/server.py")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    assert server_lines < 400, f"web/server.py has {server_lines} lines"


# -------------------------------------------------- P0-1 MCP org-lock bypass


def _patch_org_lock(
    monkeypatch: pytest.MonkeyPatch,
    locked: PrivacyConfig | None,
    *,
    locked_failure: bool = False,
) -> None:
    status = SimpleNamespace(locked=locked is not None, locked_failure=locked_failure)
    loader = lambda: (locked, status)  # noqa: E731
    monkeypatch.setattr(
        "video_scribe.mcp.server.load_active_org_policy_with_status", loader
    )
    monkeypatch.setattr(
        "video_scribe.privacy.governance.load_active_org_policy_with_status", loader
    )


def _mcp_server(tmp_path: Path, calls: list[dict[str, object]]) -> VideoScribeMCPServer:
    return VideoScribeMCPServer(
        config=AppConfig(),
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
        vlm_checker=lambda **kwargs: calls.append(kwargs),
    )


def test_mcp_omitted_profile_honours_locked_local_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = PrivacyConfig.strict_default().model_copy(
        update={"processing_profile": ProcessingProfile.LOCAL_ONLY}
    )
    _patch_org_lock(monkeypatch, locked)
    calls: list[dict[str, object]] = []
    server = _mcp_server(tmp_path, calls)
    job_config = server._build_job_config()
    assert job_config.privacy.enabled
    assert (
        job_config.privacy.effective_processing_profile
        == ProcessingProfile.LOCAL_ONLY
    )
    result = server._tool_check_vlm({})
    assert result["ok"] is False
    assert result["error"] == "LOCAL_ONLY"
    assert result["reachable"] is False
    assert calls == []


def test_mcp_omitted_profile_honours_locked_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = PrivacyConfig.strict_default().model_copy(
        update={"mode": PrivacyMode.OFFLINE}
    )
    _patch_org_lock(monkeypatch, locked)
    calls: list[dict[str, object]] = []
    server = _mcp_server(tmp_path, calls)
    assert server._build_job_config().privacy.mode == PrivacyMode.OFFLINE
    result = server._tool_check_vlm({})
    assert result["ok"] is False
    assert result["error"] == "OFFLINE_MODE"
    assert calls == []


def test_mcp_omitted_profile_fails_closed_on_corrupt_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_org_lock(monkeypatch, None, locked_failure=True)
    calls: list[dict[str, object]] = []
    server = _mcp_server(tmp_path, calls)
    assert server._build_job_config().privacy.enabled
    result = server._tool_check_vlm({})
    assert result["ok"] is False
    assert result["error"] in {"LOCAL_ONLY", "OFFLINE_MODE"}
    assert calls == []


# ------------------------------------------- P0-2 privacy options propagation


def test_privacy_submission_options_are_extracted_and_forwarded() -> None:
    raw = {
        "processing_profile": "task_minimal",
        "privacy_mode": "strict",
        "privacy_policy": {"mode": "strict"},
        "watermark_attenuation": "on",
    }
    extracted = privacy_governance_views.extract_privacy_submission_options(raw)
    assert extracted == raw
    empty = privacy_governance_views.extract_privacy_submission_options(None)
    assert set(empty) == {
        "privacy_mode",
        "privacy_policy",
        "processing_profile",
        "watermark_attenuation",
    }
    assert all(value is None for value in empty.values())

    common = parse_common_job_options(raw, "en")
    assert common["processing_profile"] == "task_minimal"
    assert common["privacy_mode"] == "strict"
    assert common["privacy_policy"] == {"mode": "strict"}
    config = build_job_config(AppConfig(), common)
    assert config.privacy.effective_processing_profile == ProcessingProfile.TASK_MINIMAL


def test_extract_from_scan_options_preserve_privacy_choices() -> None:
    record = SimpleNamespace(
        options={
            "processing_profile": "task_minimal",
            "privacy_mode": "strict",
            "privacy_policy": {"mode": "strict"},
            "watermark_attenuation": "on",
        }
    )
    options = build_extract_from_scan_options(
        record,
        keep_ids=["f1"],
        roi_norm=None,
        formats=None,
        default_formats=[],
        default_lang="en",
    )
    assert options["processing_profile"] == "task_minimal"
    assert options["privacy_mode"] == "strict"
    assert options["privacy_policy"] == {"mode": "strict"}
    assert options["watermark_attenuation"] == "on"


def test_build_submission_record_uses_privacy_helper() -> None:
    source = inspect.getsource(
        __import__(
            "video_scribe.web.job_execution",
            fromlist=["build_submission_record"],
        ).build_submission_record
    )
    assert "extract_privacy_submission_options(merged_payload)" in source


# ------------------------------------------------- P1-1 boundary arbiter


def _structured_arbiter(
    tmp_path: Path, captured: list[dict[str, object]], changes=None, *, text=""
):
    engine = PrivacyPolicyEngine(_config(ProcessingProfile.STRUCTURED_ONLY))
    gateway = PrivacyGateway(
        store=JobStore(tmp_path / f"job-{len(captured)}"),
        policy_engine=engine,
        dns_resolver=_resolver,
    )
    arbiter = SyncOpenAIBoundaryArbiter(
        _arbiter_config(),  # type: ignore[arg-type]
        privacy_gateway=gateway,
        privacy_authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )

    def fake_post(payload: dict[str, object], **kwargs: object) -> dict[str, object]:
        messages = payload["messages"]
        assert isinstance(messages, list)
        task_content = json.loads(messages[1]["content"])
        captured.append(task_content)
        payload_changes = changes(task_content) if changes else []
        response = {
            "schema_version": "h7.result.v1",
            "task_id": task_content["task_id"],
            "task_kind": task_content["task_kind"],
            "proposed_changes": payload_changes,
            "uncertainties": [],
            "detail": text,
        }
        return {"choices": [{"message": {"content": json.dumps(response)}}]}

    arbiter._post_privacy = fake_post  # type: ignore[method-assign]
    return arbiter


def test_boundary_arbiter_task_ids_are_unique(tmp_path: Path) -> None:
    captured: list[dict[str, object]] = []
    arbiter = _structured_arbiter(tmp_path, captured)
    left, right = _blocks()
    arbiter(left, right)
    arbiter(left, right)
    assert len(captured) == 2
    assert captured[0]["task_id"] != captured[1]["task_id"]


def test_boundary_arbiter_assigns_ids_to_empty_blocks(tmp_path: Path) -> None:
    captured: list[dict[str, object]] = []
    arbiter = _structured_arbiter(tmp_path, captured)
    left = [DocumentBlock(block_id="", block_type=BlockType.PARAGRAPH, text="left")]
    right = [DocumentBlock(block_id="r1", block_type=BlockType.PARAGRAPH, text="right")]
    merged, _detail = arbiter(left, right)
    assert [block["block_id"] for block in captured[0]["blocks"]] == ["arb_000", "r1"]
    assert [block.block_id for block in merged] == ["", "r1"]


def test_boundary_arbiter_rejects_malicious_cloud_edits(tmp_path: Path) -> None:
    captured: list[dict[str, object]] = []

    def make_change(proposed_text: str):
        digest = compute_baseline_block_digest(
            DocumentBlock(block_id="l1", block_type=BlockType.PARAGRAPH, text="left")
        )
        return [
            {
                "target_block_id": "l1",
                "expected_baseline_sha256": digest,
                "change_kind": "layout_normalize",
                "proposed_text": proposed_text,
                "is_model_derived": False,
                "rationale": "polish",
            }
        ]

    for malicious in ("https://evil.example", "<script>alert(1)</script>", "left 999"):
        arbiter = _structured_arbiter(
            tmp_path, captured, changes=lambda _tc, text=malicious: make_change(text)
        )
        left, right = _blocks()
        merged, detail = arbiter(left, right)
        assert [block.text for block in merged] == ["left", "right"]
        assert "rejected" in detail or "validation" in detail


def test_direct_arbiter_without_gateway_cannot_bypass_org_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = PrivacyConfig.strict_default().model_copy(
        update={"processing_profile": ProcessingProfile.LOCAL_ONLY}
    )
    _patch_org_lock(monkeypatch, locked)
    arbiter = SyncOpenAIBoundaryArbiter(_arbiter_config())  # type: ignore[arg-type]
    left, right = _blocks()
    with pytest.raises(PrivacyPolicyError) as excinfo:
        arbiter(left, right)
    assert excinfo.value.decision == PrivacyDecision.LOCAL_ONLY


# ---------------------------------------------------- P1-2 chart sanitation


def test_chart_fields_are_pseudonymized_before_wire() -> None:
    block = DocumentBlock(block_id="f1", block_type=BlockType.FIGURE)
    bundle = _project(
        [block],
        TaskKind.CHART_REBUILD,
        chart_structures_by_block={
            "f1": {
                "chart_nodes": ("alice@example.com", "bob@example.com"),
                "chart_edges": (("alice@example.com", "emails", "bob@example.com"),),
                "chart_series_labels": ("alice@example.com",),
            }
        },
        privacy_config=PrivacyConfig.strict_default(),
    )
    assert bundle.decision == PrivacyDecision.ALLOW
    body = bundle.wire_body_bytes
    assert b"alice@example.com" not in body
    assert b"bob@example.com" not in body


def test_chart_credential_fails_closed() -> None:
    block = DocumentBlock(block_id="f1", block_type=BlockType.FIGURE)
    bundle = _project(
        [block],
        TaskKind.CHART_REBUILD,
        chart_structures_by_block={
            "f1": {"chart_nodes": ("sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",)}
        },
        privacy_config=PrivacyConfig.strict_default(),
    )
    assert bundle.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in bundle.reason_codes
    assert bundle.wire_body_bytes == b""


def test_cross_page_split_secret_in_chart_nodes_blocks() -> None:
    blocks = [
        DocumentBlock(block_id="f1", block_type=BlockType.FIGURE),
        DocumentBlock(block_id="f2", block_type=BlockType.FIGURE),
    ]
    bundle = _project(
        blocks,
        TaskKind.CHART_REBUILD,
        chart_structures_by_block={
            "f1": {"chart_nodes": ("sk-ABCD",)},
            "f2": {"chart_nodes": ("EFGHIJKLMNOPQRSTUVWXYZ012345",)},
        },
        privacy_config=PrivacyConfig.strict_default(),
    )
    assert bundle.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in bundle.reason_codes


def test_cross_page_split_secret_in_symbol_definitions_blocks() -> None:
    blocks = [
        DocumentBlock(block_id="e1", block_type=BlockType.EQUATION),
        DocumentBlock(block_id="e2", block_type=BlockType.EQUATION),
    ]
    bundle = _project(
        blocks,
        TaskKind.EQUATION_EXPLAIN,
        symbol_definitions_by_block={
            "e1": {"k": "sk-ABCD"},
            "e2": {"EFGHIJKLMNOPQRSTUVWXYZ012345": "x"},
        },
        privacy_config=PrivacyConfig.strict_default(),
    )
    assert bundle.decision == PrivacyDecision.BLOCK
    assert ReasonCode.CREDENTIAL_DETECTED in bundle.reason_codes


# -------------------------------------------- P1-3 approve persists profile


def test_approve_privacy_persists_tightened_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_root = tmp_path
    store = JobStore(work_root / JOB_ID)
    store.upsert_privacy_job(
        JOB_ID,
        privacy_mode=PrivacyMode.STANDARD,
        state="prepared",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED.value,
        policy_fingerprint="a" * 64,
        policy_snapshot=_clamp_non_media_profile_flags(
            _config(ProcessingProfile.STRUCTURED_ONLY)
        ).model_dump(mode="json"),
    )
    monkeypatch.setattr("video_scribe.web.privacy_views.stale_z1", lambda *a, **k: False)
    monkeypatch.setattr(JobStore, "load_keyframes", lambda self: [object()])
    result = privacy_views.approve_job_privacy(
        work_root,
        JOB_ID,
        grantor_role="owner",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        allowed_categories=[MarkCategory.TEXT_ENTITY],
        allowed_purposes=[RequestPurpose.RECOGNIZE_BATCH],
        allowed_destination_ids=["cloud1"],
        processing_profile="task_minimal",
    )
    assert result["processing_profile"] == "task_minimal"
    payload = privacy_views.get_job_privacy_payload(work_root, JOB_ID)
    assert payload["processing_profile"] == "task_minimal"
    resolved = resolve_effective_job_privacy_config(store, JOB_ID, PrivacyConfig())
    assert resolved.processing_profile == ProcessingProfile.TASK_MINIMAL


# ------------------------------------------------------- P2 parity checks


def test_gateway_content_char_count_includes_target_language() -> None:
    content = SimpleNamespace(target_language="zh-CN", blocks=[])
    assert PrivacyGateway._content_char_count(content) == len("zh-CN")


def test_diagnose_endpoint_distinguishes_local_only_and_offline() -> None:
    config = RecognitionConfig(
        api_key="sk-test", base_url="https://api.example.com/v1", model="gpt-x"
    )
    local_only = PrivacyConfig.strict_default().model_copy(
        update={"enabled": True, "processing_profile": ProcessingProfile.LOCAL_ONLY}
    )
    health = check_vlm_endpoint(config, privacy_config=local_only)
    assert health.error == "LOCAL_ONLY"
    offline = PrivacyConfig.strict_default().model_copy(
        update={"enabled": True, "mode": PrivacyMode.OFFLINE}
    )
    assert check_vlm_endpoint(config, privacy_config=offline).error == "OFFLINE_MODE"


def test_asr_projection_enforces_profile_and_language() -> None:
    kwargs = _common_kwargs(
        TaskKind.SUMMARIZE_TRANSLATE, purpose=RequestPurpose.AUDIO_ASR
    )
    local = build_h7_asr_projection(
        cues=[{"start_sec": 1.0, "end_sec": 2.0, "text": "hello"}],
        privacy_config=PrivacyConfig.strict_default(),
        authorization=_auth(RequestPurpose.AUDIO_ASR),
        processing_profile=ProcessingProfile.LOCAL_ONLY,
        **{k: v for k, v in kwargs.items() if k != "processing_profile"},
    )
    assert local.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE in local.reason_codes

    offline = build_h7_asr_projection(
        cues=[{"start_sec": 1.0, "end_sec": 2.0, "text": "hello"}],
        privacy_config=PrivacyConfig.strict_default().model_copy(
            update={"mode": PrivacyMode.OFFLINE}
        ),
        authorization=_auth(RequestPurpose.AUDIO_ASR),
        **kwargs,
    )
    assert offline.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.OFFLINE_MODE in offline.reason_codes

    empty = build_h7_asr_projection(
        cues=[],
        privacy_config=PrivacyConfig.strict_default(),
        authorization=_auth(RequestPurpose.AUDIO_ASR),
        **kwargs,
    )
    assert empty.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.CONTENT_LOSS in empty.reason_codes

    translated = build_h7_asr_projection(
        cues=[{"start_sec": 1.0, "end_sec": 2.0, "text": "hello"}],
        privacy_config=PrivacyConfig.strict_default(),
        authorization=_auth(RequestPurpose.AUDIO_ASR),
        target_language="zh-CN",
        **kwargs,
    )
    assert translated.decision == PrivacyDecision.ALLOW
    assert translated.content is not None
    assert translated.content.target_language == "zh-CN"


# ------------------------------------------------- H7-C R2 regression lock-ins


def test_boundary_arbiter_locked_profile_without_gateway_fails_closed_and_routes_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = _config(ProcessingProfile.SANITIZED_MEDIA)
    _patch_org_lock(monkeypatch, locked)

    bare = SyncOpenAIBoundaryArbiter(_arbiter_config())  # type: ignore[arg-type]
    left, right = _blocks()
    with pytest.raises(PrivacyPolicyError) as excinfo:
        bare(left, right)
    assert excinfo.value.decision == PrivacyDecision.BLOCK
    assert ReasonCode.UNVALIDATED_CONTEXT in excinfo.value.reason_codes
    assert bare._client is None

    engine = PrivacyPolicyEngine(_config(ProcessingProfile.SANITIZED_MEDIA))
    gateway = PrivacyGateway(
        store=JobStore(tmp_path / "job-r2"),
        config=_config(ProcessingProfile.SANITIZED_MEDIA),
        policy_engine=engine,
        dns_resolver=_resolver,
    )
    arbiter = SyncOpenAIBoundaryArbiter(
        _arbiter_config(),  # type: ignore[arg-type]
        privacy_gateway=gateway,
        privacy_authorization=_auth(),
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
    )
    # Routing must follow privacy_active, not the possibly stale constructor flag.
    arbiter._privacy_enabled = False
    privacy_payloads: list[dict[str, object]] = []

    def forbid_plaintext(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("privacy-active arbiter used the plaintext POST path")

    def fake_privacy_post(payload: dict[str, object], **_kwargs: object) -> dict[str, object]:
        privacy_payloads.append(payload)
        return {"choices": [{"message": {"content": "{}"}}]}

    monkeypatch.setattr(arbiter, "_get_client", forbid_plaintext)
    monkeypatch.setattr(arbiter, "_post_privacy", fake_privacy_post)
    merged, _detail = arbiter(left, right)
    assert privacy_payloads
    assert [block.text for block in merged] == ["left", "right"]


def test_diagnose_vlm_connection_local_only_short_circuits_zero_calls_and_cli_exit_11(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_builds: list[dict[str, object]] = []

    def forbid_client(**kwargs: object) -> object:
        client_builds.append(kwargs)
        raise AssertionError("LOCAL_ONLY diagnostics must not build an HTTP client")

    monkeypatch.setattr(settings_store, "create_passthrough_sync_client", forbid_client)
    local_only = PrivacyConfig.strict_default().model_copy(
        update={"enabled": True, "processing_profile": ProcessingProfile.LOCAL_ONLY}
    )
    diag = settings_store.diagnose_vlm_connection(
        group="cloud",
        base_url="https://api.example.com/v1",
        model="gpt-x",
        api_key="sk-test",
        privacy_config=local_only,
    )
    assert diag["ok"] is False
    assert diag["code"] == "LOCAL_ONLY"
    assert client_builds == []

    result = CliRunner().invoke(
        cli_app,
        [
            "check-vlm",
            "--processing-profile",
            "local_only",
            "--base-url",
            "https://api.example.com/v1",
            "--model",
            "gpt-x",
            "--json",
        ],
        env={"COLUMNS": "200", "VIDEO_SCRIBE_VLM_API_KEY": "sk-test"},
    )
    assert result.exit_code == EXIT_LOCAL_ONLY
    assert '"LOCAL_ONLY"' in result.output
    assert client_builds == []


def test_asr_projection_fails_closed_when_config_effective_profile_is_local_only() -> None:
    local_only_config = PrivacyConfig.strict_default().model_copy(
        update={"processing_profile": ProcessingProfile.LOCAL_ONLY}
    )
    bundle = build_h7_asr_projection(
        cues=[{"start_sec": 1.0, "end_sec": 2.0, "text": "hello"}],
        privacy_config=local_only_config,
        authorization=_auth(RequestPurpose.AUDIO_ASR),
        **_common_kwargs(
            TaskKind.SUMMARIZE_TRANSLATE, purpose=RequestPurpose.AUDIO_ASR
        ),
    )
    assert bundle.decision == PrivacyDecision.LOCAL_ONLY
    assert ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE in bundle.reason_codes
    assert bundle.wire_body_bytes == b""


def test_privacy_scan_emits_org_locked_effective_processing_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = PrivacyConfig.strict_default().model_copy(
        update={"mode": PrivacyMode.OFFLINE}
    )
    monkeypatch.setattr(
        "video_scribe.cli_privacy.load_org_locked_policy", lambda: locked
    )
    monkeypatch.setattr(
        "video_scribe.cli_privacy._load_base_config", lambda: AppConfig()
    )
    target = tmp_path / "sample.bin"
    target.write_bytes(b"nothing to see")
    result = CliRunner().invoke(cli_app, ["privacy", "scan", str(target), "--json"])
    assert result.exit_code == EXIT_LOCAL_ONLY
    payload = json.loads(result.stdout)
    assert payload["org_locked_processing_profile"] == "local_only"
    assert payload["processing_profile"] == "sanitized_media"
    assert payload["effective_processing_profile"] == "local_only"
