"""Regression tests for the 5 field-hardening fixes (CLI formats, privacy policy merge,
8B VLM JSON repair/retry, implicit paragraph overlap & ancestor header strip, visual 1D edge guard).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import cv2
import httpx
import numpy as np
import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import _apply_export_formats, _parse_export_formats, app
from video_scribe.cli_privacy import resolve_cli_privacy_config
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.privacy.visual_detector import detect_repeated_visual_marks
from video_scribe.recognition.openai_vlm import (
    OpenAIVLMRecognizer,
    _decode_json_object,
    repair_json_text,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.privacy import MarkCategory, PrivacyMode, SourceRef
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode
from video_scribe.stitching.pipeline import DocumentStitcher

# ---------------------------------------------------------------------------
# 1. CLI --format / -f propagation
# ---------------------------------------------------------------------------


def test_parse_and_apply_export_formats_supports_repeatable_and_comma() -> None:
    parsed = _parse_export_formats(["md", "docx,pdf", "json", "md"])
    assert parsed == [
        ExportFormat.MARKDOWN,
        ExportFormat.DOCX,
        ExportFormat.PDF,
        ExportFormat.JSON_IR,
    ]

    class _StubPipeline:
        def __init__(self) -> None:
            self.config = AppConfig()

    stub = _StubPipeline()
    _apply_export_formats(stub, parsed)  # type: ignore[arg-type]
    assert stub.config.export.formats == [
        ExportFormat.MARKDOWN,
        ExportFormat.DOCX,
        ExportFormat.PDF,
        ExportFormat.JSON_IR,
    ]


def test_cli_extract_propagates_formats_to_pipeline_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from video_scribe import cli as cli_mod

    video = tmp_path / "demo.mp4"
    video.write_bytes(b"stub")
    captured_formats: list[ExportFormat] = []

    class _FakePipeline:
        def __init__(self) -> None:
            self.config = AppConfig()

        def extract(self, _video: Path, **_kwargs: Any) -> Any:
            captured_formats.extend(self.config.export.formats)
            raise RuntimeError("stop-after-capture")

    monkeypatch.setattr(cli_mod, "_pipeline", lambda *a, **kw: _FakePipeline())
    result = CliRunner().invoke(
        app,
        ["extract", str(video), "-f", "md", "-f", "docx", "-f", "pdf", "-f", "json"],
    )
    assert result.exit_code == 1
    assert captured_formats == [
        ExportFormat.MARKDOWN,
        ExportFormat.DOCX,
        ExportFormat.PDF,
        ExportFormat.JSON_IR,
    ]


# ---------------------------------------------------------------------------
# 2. Privacy CLI --policy preserves approved_destinations while org lock wins
# ---------------------------------------------------------------------------


def test_resolve_cli_privacy_config_preserves_explicit_policy_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    policy_path = tmp_path / "local_ollama_policy.yaml"
    policy_path.write_text(
        """
schema_version: 1
enabled: true
mode: strict
approved_destinations:
  - destination_id: local_ollama
    trust_class: local_trusted_runtime
    scheme: http
    host: 127.0.0.1
    port: 11434
    path_prefix: /v1
    allowed_models: [qwen3-vl:8b-instruct]
    allowed_purposes: [recognize_batch]
    require_tls: false
""".strip(),
        encoding="utf-8",
    )

    effective = resolve_cli_privacy_config(
        AppConfig(), privacy_mode="strict", privacy_policy=policy_path
    )
    assert effective.enabled is True
    assert effective.mode == PrivacyMode.STRICT
    assert [d.destination_id for d in effective.approved_destinations] == ["local_ollama"]

    # An organization lock with empty approved_destinations must still win unconditionally.
    org_policy = tmp_path / "org_policy.yaml"
    org_policy.write_text(
        "privacy:\n  enabled: true\n  mode: strict\n  approved_destinations: []\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(org_policy))
    locked = resolve_cli_privacy_config(
        AppConfig(), privacy_mode="strict", privacy_policy=policy_path
    )
    assert locked.approved_destinations == []


# ---------------------------------------------------------------------------
# 3. 8B VLM nested unescaped quotes repair & malformed-JSON retry
# ---------------------------------------------------------------------------


def test_repair_json_text_handles_unescaped_quotes_inside_code_block() -> None:
    broken = (
        '{"blocks": [{"type": "code", "language": "json", "text": '
        '"# Agent trajectory\n'
        '{role: "tool", content: "EUR->USD: 2282608.7" },\n'
        '{role: "assistant", reasoning: "ok", content: "FINAL ANSWER: $9,602,895.73" }\n'
        '"}]}'
    )
    repaired = repair_json_text(broken)
    parsed = _decode_json_object(repaired)
    assert len(parsed["blocks"]) == 1
    assert 'FINAL ANSWER: $9,602,895.73' in parsed["blocks"][0]["text"]
    assert '{role: "tool"' in parsed["blocks"][0]["text"]


@pytest.mark.asyncio
async def test_recognize_batch_retries_on_malformed_json_and_empty_missing_blocks(
    tmp_path: Path,
) -> None:
    img_path = tmp_path / "kf_00000.png"
    Image.new("RGB", (64, 64), color=(255, 255, 255)).save(img_path)
    kf = KeyframeRecord(
        frame_id="kf_00000",
        seq_index=0,
        timestamp_sec=0.0,
        frame_index=0,
        image_path=str(img_path),
        width=64,
        height=64,
        sharpness=100.0,
        trigger_kind=FrameTriggerKind.INITIAL,
    )
    responses = [
        "not json at all <<< broken",
        json.dumps({"unexpected": ["no blocks key"]}),
        json.dumps(
            {
                "blocks": [
                    {"type": "paragraph", "text": "Recovered on third attempt."}
                ]
            }
        ),
    ]
    call_count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        body = responses[min(call_count, len(responses) - 1)]
        call_count += 1
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": body}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    cfg = RecognitionConfig(
        provider="ollama",
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3-vl:8b-instruct",
        max_retries=2,
        temperature=0.0,
        photo_enhance="off",
    )
    rec = OpenAIVLMRecognizer(
        cfg, transport=httpx.MockTransport(handler)
    )
    try:
        result = await rec.recognize_batch("batch_0000", 0, [kf])
    finally:
        await rec.aclose()

    assert call_count == 3
    assert len(result.blocks) == 1
    assert result.blocks[0].text == "Recovered on third attempt."
    assert result.prompt_tokens == 30
    assert result.completion_tokens == 15


# ---------------------------------------------------------------------------
# 4. Implicit cross-batch paragraph overlap trimming & ancestor header stripping
# ---------------------------------------------------------------------------


def test_stitcher_trims_unflagged_paragraph_overlap_and_strips_regressed_running_header() -> None:
    shared_mid = (
        "这里需要厘清一个常见的误解，关键在于分清两件事的归属。"
        "强化学习写进参数的是决策策略，工具本身及其执行则由 Agent 框架提供，"
        "因此编排循环并没有消失，而是从客户端移到了服务端，决策权交给了模型。"
    )
    b0 = BatchRecognitionResult(
        batch_id="batch_0",
        batch_index=0,
        frame_ids=["kf_0"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=1,
                text="1.1 现代 Agent",
            ),
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text="1.1.2 工具：Agent 的手脚",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="前置说明文字。" + shared_mid,
                provenance=ProvenanceRef(
                    frame_ids=["kf_0"], timestamp_start=0.0, timestamp_end=1.0
                ),
            ),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="batch_1",
        batch_index=1,
        frame_ids=["kf_1"],
        blocks=[
            # Stray running chapter header with regressed ancestor numbering (1.1 after 1.1.2)
            DocumentBlock(block_type=BlockType.HEADING, heading_level=1, text="1.1 现代 Agent"),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="的误解，" + shared_mid[10:] + "\nKimi K3 在 Agent 任务中展现了长链稳定性。",
                provenance=ProvenanceRef(
                    frame_ids=["kf_1"], timestamp_start=1.0, timestamp_end=2.0
                ),
            ),
        ],
    )
    doc, _decisions = DocumentStitcher().stitch(
        [b0, b1],
        job_id="j_overlap",
        source_video="demo.mp4",
        detected_mode=MotionMode.SCROLL,
    )
    full_text = "\n".join(b.text for b in doc.blocks)
    # Stray regressed "1.1 现代 Agent" heading removed (only the opening one survives)
    assert sum(1 for b in doc.blocks if b.text == "1.1 现代 Agent") == 1
    # Overlapping long passage appears exactly once, and the new tail is preserved
    assert full_text.count("关键在于分清两件事的归属") == 1
    assert "Kimi K3 在 Agent 任务中展现了长链稳定性" in full_text


# ---------------------------------------------------------------------------
# 5. Visual detector rejects 1D flowchart/bezel lines while keeping 2D watermarks
# ---------------------------------------------------------------------------


def test_visual_repeat_rejects_flowchart_boxes_and_dark_bezel_but_keeps_watermarks() -> None:
    canvas = np.full((900, 1200, 3), 245, dtype=np.uint8)
    # Dark monitor bezel on bottom and right edge + realistic subtle horizontal UI dividers
    canvas[830:, :, :] = 18
    canvas[:, 1150:, :] = 20
    # Dark-ink flowchart boxes with distinct text labels + light horizontal drop shadows
    labels = ["Input", "Gate", "PID", "LTC", "Bus", "Out"]
    idx = 0
    for y in (120, 340, 560):
        for x in (140, 560):
            # Subtle 1D drop shadow beneath each box (common false-positive trigger)
            cv2.rectangle(canvas, (x + 3, y + 111), (x + 283, y + 123), (218, 218, 218), -1)
            cv2.rectangle(canvas, (x, y), (x + 280, y + 110), (45, 45, 45), 2)
            cv2.putText(
                canvas,
                labels[idx],
                (x + 70, y + 65),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.9,
                (30, 30, 30),
                2,
                cv2.LINE_AA,
            )
            idx += 1
    diagram_img = Image.fromarray(canvas)
    findings = detect_repeated_visual_marks(
        diagram_img,
        source=SourceRef(job_id="j_diag", source_id="s_diag", frame_id="kf_diag"),
    )
    assert findings == []

    # Overlaying genuine faint horizontal tiled watermarks must still be detected
    wm = canvas.astype(np.float32)
    tile = np.zeros((90, 240, 3), dtype=np.uint8)
    cv2.putText(
        tile,
        "CONFIDENTIAL",
        (10, 60),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.95,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )
    mask = tile[:, :, 0] > 40
    for px, py in ((100, 90), (640, 90), (360, 380), (100, 660), (640, 660)):
        sub = mask[: min(820 - py, 90), : min(1140 - px, 240)]
        for ch in range(3):
            region = wm[py : py + sub.shape[0], px : px + sub.shape[1], ch]
            region[sub] = 0.80 * region[sub] + 0.20 * 145.0
    wm_img = Image.fromarray(np.clip(wm, 0, 255).astype(np.uint8))
    wm_findings = detect_repeated_visual_marks(
        wm_img,
        source=SourceRef(job_id="j_wm", source_id="s_wm", frame_id="kf_wm"),
    )
    assert len(wm_findings) >= 3
    assert all(f.category == MarkCategory.VIS_REPEAT for f in wm_findings)


# ---------------------------------------------------------------------------
# 6. Red-team adversarial edge cases
# ---------------------------------------------------------------------------


def test_parse_export_formats_rejects_empty_or_comma_only() -> None:
    import typer

    with pytest.raises((SystemExit, typer.Exit)):
        _parse_export_formats([""])
    with pytest.raises((SystemExit, typer.Exit)):
        _parse_export_formats([" , , "])


def test_repair_json_handles_swapped_closing_brackets_and_trailing_prose() -> None:
    # Exact pattern observed on local 8B VLM: `"]}]` instead of `"}]}`
    swapped = (
        '{"blocks": [{"type":"code","language":"python",'
        '"text":"content: \\"FINAL ANSWER: $9,602,895.73\\" }\\n"]}]'
    )
    parsed = _decode_json_object(swapped)
    assert len(parsed["blocks"]) == 1
    assert "FINAL ANSWER" in parsed["blocks"][0]["text"]

    # Root object with repairable newline followed by trailing model prose
    with_prose = '{"blocks": [{"type": "paragraph", "text": "line1\nline2"}]} Done.'
    parsed_prose = _decode_json_object(with_prose)
    assert parsed_prose["blocks"][0]["text"] == "line1\nline2"

    # Mid-page max_tokens truncation must NOT be auto-closed into a valid outer
    # {"blocks": [...]} object (so recognize_batch triggers retry instead of dropping text).
    truncated = (
        '{"blocks": [{"type": "heading", "text": "1.1 Intro"}, '
        '{"type": "paragraph", "text": "Cut off mid-sen'
    )
    with pytest.raises(json.JSONDecodeError):
        json.loads(repair_json_text(truncated))
    # Even if _decode_json_object falls back to an inner block dict, it must never
    # fabricate a truncated "blocks" list.
    try:
        fallback = _decode_json_object(truncated)
    except Exception:
        fallback = {}
    assert "blocks" not in fallback


def test_implicit_overlap_preserves_distinct_numbered_items_interior_matches_and_unicode() -> None:
    # P0-1: distinct leading numbered prefix must NEVER be erased
    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "Step 1: Initialize the database connection pool and validate all "
                    "schema migrations."
                ),
            )
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "Step 2: Initialize the database connection pool and validate all "
                    "schema migrations."
                ),
            )
        ],
    )
    doc, _ = DocumentStitcher().stitch([b0, b1], job_id="j_num", source_video="v.mp4")
    assert len(doc.blocks) == 2
    assert "Step 1:" in doc.blocks[0].text and "Step 2:" in doc.blocks[1].text

    # P0-2: interior sentence match inside left must NOT delete right
    repeated = "Streaming extraction maintains constant memory across multi-hour recordings."
    b2 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    repeated
                    + " Additional detailed architecture notes follow right after this sentence."
                ),
            )
        ],
    )
    b3 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text=repeated)],
    )
    doc_int, _ = DocumentStitcher().stitch([b2, b3], job_id="j_int", source_video="v.mp4")
    assert len(doc_int.blocks) == 2

    # P1-3: Unicode casefold expansion (ß -> ss, ﬁ -> fi) must never crash or corrupt slicing
    shared_uni = "Maßnahmen für ﬁnale Prüfungen und Straße-Veriﬁkation bleiben vollständig stabil."
    b4 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text="Einleitung: " + shared_uni)],
    )
    b5 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=shared_uni + " Abschlussbericht folgt.",
            )
        ],
    )
    doc_uni, _ = DocumentStitcher().stitch([b4, b5], job_id="j_uni", source_video="v.mp4")
    assert len(doc_uni.blocks) == 1
    assert "Abschlussbericht folgt." in doc_uni.blocks[0].text
    assert doc_uni.blocks[0].text.count("Maßnahmen") == 1

