"""PR-009 redaction-uncertainty propagation tests."""

from __future__ import annotations

import re

from video_scribe.config import PrivacyConfig
from video_scribe.export.markdown import render_markdown
from video_scribe.export.report import build_report_payload
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.recognition.openai_vlm import parse_blocks_payload
from video_scribe.recognition.prompts import build_user_prompt
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportOptions
from video_scribe.schemas.privacy import PrivacyDecision, ReasonCode, SourceRef
from video_scribe.stitching.aligner import align_overlap
from video_scribe.stitching.healer import heal_boundary


def _source() -> SourceRef:
    return SourceRef(job_id="job_pr009", source_id="src_pr009", frame_id="f_001")


def _block(
    block_id: str = "b1",
    *,
    text: str = "Paragraph",
    block_type: BlockType = BlockType.PARAGRAPH,
    truncated_top: bool = False,
    truncated_bottom: bool = False,
    redaction_uncertain: bool = False,
) -> DocumentBlock:
    return DocumentBlock(
        block_id=block_id,
        block_type=block_type,
        text=text,
        truncated_top=truncated_top,
        truncated_bottom=truncated_bottom,
        redaction_uncertain=redaction_uncertain,
        provenance=ProvenanceRef(
            frame_ids=["kf_00000"],
            timestamp_start=0.0,
            timestamp_end=1.0,
            batch_id="batch_0000",
        ),
    )


def test_default_prompt_is_byte_identical() -> None:
    default = build_user_prompt(0, [])
    explicit_none = build_user_prompt(0, [], redacted_frame_regions=None)
    assert default == explicit_none
    assert "REDACTION NOTICE" not in default


def test_redaction_notice_is_neutral_and_passes_validator() -> None:
    prompt = build_user_prompt(0, [], redacted_frame_regions={0: 2})
    assert "REDACTION NOTICE" in prompt
    assert "redaction_uncertain" in prompt
    assert "[REDACTED]" in prompt
    assert "Frame 0 (2 region(s))" in prompt
    banned = re.compile(
        r"\b(?:SECRET|PROTECTED|CONFIDENTIAL)\b|绝密|机密|受保护",
        re.IGNORECASE,
    )
    assert banned.search(prompt) is None

    validator = PrivacyValidator(
        PrivacyPolicyEngine(PrivacyConfig(enabled=True, require_authorization=False))
    )
    decisions: list[PrivacyDecision] = []
    reasons: list[ReasonCode] = []

    def require(decision: PrivacyDecision, *codes: ReasonCode) -> None:
        decisions.append(decision)
        reasons.extend(codes)

    validator._scan_text(prompt, (), require)
    assert reasons == []


def test_parse_blocks_payload_reads_redaction_uncertain() -> None:
    blocks = parse_blocks_payload(
        {
            "blocks": [
                {"type": "paragraph", "text": "Visible [REDACTED]", "redaction_uncertain": True},
                {"type": "paragraph", "text": "Clean"},
            ]
        }
    )
    assert blocks[0].redaction_uncertain is True
    assert blocks[1].redaction_uncertain is False


def test_aligner_preserves_redaction_uncertainty() -> None:
    left = [_block("b1", text="Same paragraph", truncated_bottom=True)]
    right = [_block("b2", text="Same paragraph", redaction_uncertain=True)]
    remaining, decision, _ = align_overlap(
        left, right, left_batch_id="batch_0000", right_batch_id="batch_0001"
    )
    assert remaining == []
    assert decision.dropped_right_blocks == 1
    assert left[0].redaction_uncertain is True


def test_healer_preserves_redaction_uncertainty() -> None:
    left = [_block("b1", text="alpha beta", truncated_bottom=True)]
    right = [_block("b2", text="gamma delta", truncated_top=True, redaction_uncertain=True)]
    result = heal_boundary(left, right)
    assert result.healed is True
    assert result.healed_block is not None
    assert result.healed_block.redaction_uncertain is True


def test_markdown_appends_warning_only_when_uncertain() -> None:
    doc = MergedDocument(
        job_id="job_pr009",
        source_video="video.mp4",
        blocks=[
            _block("b1", text="Visible text"),
            _block("b2", text="Masked text", redaction_uncertain=True),
        ],
    )
    text, _ = render_markdown(doc, ExportOptions())
    warning = (
        "> [!WARNING] [redaction_uncertain] Portions of this block overlap a masked "
        "region; occluded content was not fabricated. Verify against the local original."
    )
    assert text.count(warning) == 1
    assert f"Masked text\n\n{warning}" in text
    assert "Visible text\n\n> [!WARNING]" not in text


def test_offline_report_counts_uncertain_blocks() -> None:
    doc = MergedDocument(
        job_id="job_pr009",
        source_video="video.mp4",
        blocks=[
            _block("b1", text="Visible text"),
            _block("b2", text="Masked text", redaction_uncertain=True),
        ],
    )
    payload = build_report_payload(doc)
    assert payload["stats"]["uncertain_block_count"] == 1
    uncertain = [b for b in payload["blocks"] if "redaction_uncertain" in b["risk_tags"]]
    assert len(uncertain) == 1
    assert uncertain[0]["block_id"] == "b2"
