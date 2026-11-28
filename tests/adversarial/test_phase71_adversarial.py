"""Adversarial security, JSON-repair, credential-isolation, and CLI tests for Phase 7.1."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.recognition.openai_vlm import (
    OpenAIVLMRecognizer,
    SyncOpenAIBoundaryArbiter,
    VLMResponseError,
    _decode_json_object,
    check_vlm_endpoint,
)
from video_scribe.revision import (
    OpenAIBlockReviser,
    RevisionError,
    RevisionRequest,
    _parse_json_object,
)
from video_scribe.schemas.document_ir import BlockType, DocumentBlock
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord

runner = CliRunner()

THINK_OPEN = "<" + "think>"
THINK_CLOSE = "</" + "think>"


class TestAmbientCredentialIsolationAndRedaction:
    def test_local_endpoint_does_not_inherit_ambient_openai_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-cloud-secret-should-never-leak-locally")
        cfg = AppConfig(recognition=RecognitionConfig(provider="ollama", api_key=""))
        pipeline = VideoScribePipeline(cfg)
        effective = pipeline._effective_recognition_config()
        assert effective.api_key == ""

    def test_remote_endpoint_still_falls_back_to_openai_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-cloud-key")
        cfg = AppConfig(
            recognition=RecognitionConfig(
                provider="openai_compatible",
                base_url="https://api.openai.com/v1",
                api_key="",
            )
        )
        pipeline = VideoScribePipeline(cfg)
        effective = pipeline._effective_recognition_config()
        assert effective.api_key == "sk-cloud-key"

    def test_api_key_redacted_in_health_check_and_block_reviser_errors(self) -> None:
        secret = "sk-super-secret-xyz-987654"

        def fail_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text=f"Invalid token {secret}")

        cfg = RecognitionConfig(
            provider="openai_compatible",
            base_url="https://api.openai.com/v1",
            api_key=secret,
        )
        health = check_vlm_endpoint(cfg, transport=httpx.MockTransport(fail_handler))
        assert health.reachable is True
        assert secret not in (health.error or "")
        assert secret not in (health.hint or "")

        client = httpx.Client(transport=httpx.MockTransport(fail_handler))
        reviser = OpenAIBlockReviser(cfg, client=client)
        with pytest.raises(RevisionError) as exc_info:
            reviser(
                RevisionRequest(
                    job_id="job_1",
                    block_id="blk_00001",
                    status="flagged",
                    review_note="fix",
                    block=DocumentBlock(
                        block_id="blk_00001",
                        block_type=BlockType.PARAGRAPH,
                        text="hello",
                    ),
                )
            )
        reviser.close()
        assert secret not in str(exc_info.value)

    def test_api_key_redacted_in_vlm_recognizer_and_arbiter_errors(
        self, tmp_path: Path
    ) -> None:
        secret = "sk-echoed-secret-424242"
        img_path = tmp_path / "kf_00000.png"
        Image.new("RGB", (64, 48), color=(250, 250, 250)).save(img_path, format="PNG")
        keyframe = KeyframeRecord(
            frame_id="kf_00000",
            seq_index=0,
            timestamp_sec=0.0,
            trigger_kind=FrameTriggerKind.INITIAL,
            image_path=str(img_path),
            width=64,
            height=48,
        )

        def echo_401(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text=f"Rejected key={secret} at upstream")

        cfg = RecognitionConfig(
            provider="openai_compatible",
            base_url="https://api.openai.com/v1",
            api_key=secret,
            max_retries=0,
        )
        recognizer = OpenAIVLMRecognizer(cfg, transport=httpx.MockTransport(echo_401))
        with pytest.raises(VLMResponseError) as vlm_exc:
            asyncio.run(recognizer.recognize_batch("batch_0000", 0, [keyframe]))
        asyncio.run(recognizer.aclose())
        assert secret not in str(vlm_exc.value)
        assert "[REDACTED]" in str(vlm_exc.value)

        arbiter = SyncOpenAIBoundaryArbiter(cfg, transport=httpx.MockTransport(echo_401))
        left = [DocumentBlock(block_type=BlockType.PARAGRAPH, text="Left")]
        right = [DocumentBlock(block_type=BlockType.PARAGRAPH, text="Right")]
        merged, detail = arbiter(left, right)
        arbiter.close()
        assert len(merged) == 2
        assert secret not in detail
        assert "[REDACTED]" in detail


class TestTolerantJsonAndThinkHandling:
    def test_valid_json_containing_think_tag_is_preserved_verbatim(self) -> None:
        raw = json.dumps(
            {
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": f"Example tag {THINK_OPEN}hello{THINK_CLOSE} stays intact.",
                    }
                ]
            }
        )
        parsed = _decode_json_object(raw)
        assert f"{THINK_OPEN}hello{THINK_CLOSE}" in parsed["blocks"][0]["text"]

    def test_paired_think_block_with_quotes_and_braces_before_json(self) -> None:
        raw = (
            f'{THINK_OPEN}Let me check "quotes" and {{braces}} first.{THINK_CLOSE}\n'
            '{"blocks": [{"type": "paragraph", "text": "Clean payload"}]}'
        )
        parsed = _decode_json_object(raw)
        assert parsed["blocks"][0]["text"] == "Clean payload"

    def test_unclosed_think_prefix_does_not_delete_json(self) -> None:
        raw = (
            f'{THINK_OPEN}Still reasoning without closing tag...\n'
            '{"blocks": [{"type": "heading", "text": "Title"}]}'
        )
        parsed = _decode_json_object(raw)
        assert parsed["blocks"][0]["text"] == "Title"

    def test_leading_prose_with_stray_quote_plus_latex_and_trailing_commas(self) -> None:
        raw = (
            'Here is "my" extracted result:\n'
            '{"blocks": [{"type": "equation", "text": "\\alpha + \\gamma",},]}'
        )
        parsed = _decode_json_object(raw)
        assert parsed["blocks"][0]["type"] == "equation"
        assert "\\alpha + \\gamma" in parsed["blocks"][0]["text"]

    def test_truncated_unicode_escape_and_raw_newline_in_string(self) -> None:
        raw = '{"blocks": [{"type": "paragraph", "text": "line1\nline2 \\u12 end",}]}'
        parsed = _decode_json_object(raw)
        text = parsed["blocks"][0]["text"]
        assert "line1\nline2" in text
        assert "\\u12" in text

    def test_revision_parse_repairs_think_and_latex_but_rejects_bare_list(self) -> None:
        repaired = _parse_json_object(
            f"{THINK_OPEN}checking{THINK_CLOSE}\n"
            '{"action": "update", "fields": {"text": "\\sum_{i=1}^n x_i",}, "reason": "ok",}'
        )
        assert repaired["action"] == "update"
        assert "\\sum" in repaired["fields"]["text"]

        with pytest.raises(RevisionError):
            _parse_json_object('[{"action": "update"}]')

    def test_completely_unparseable_text_still_raises(self) -> None:
        with pytest.raises(VLMResponseError):
            _decode_json_object("no json anywhere here")


class TestCliConflictsAndEnhancePropagation:
    def test_revise_rejects_vlm_flags_on_plan_only_and_apply_patch(
        self, tmp_path: Path
    ) -> None:
        review_file = tmp_path / "review.json"
        review_file.write_text("{}", encoding="utf-8")
        patch_file = tmp_path / "patch.json"
        patch_file.write_text("{}", encoding="utf-8")

        r1 = runner.invoke(
            app,
            [
                "revise",
                "--plan-only",
                "--review",
                str(review_file),
                "--provider",
                "ollama",
            ],
        )
        assert r1.exit_code == 2

        r2 = runner.invoke(
            app,
            [
                "revise",
                "--apply-patch",
                str(patch_file),
                "--model",
                "qwen2.5vl:7b",
            ],
        )
        assert r2.exit_code == 2

        r3 = runner.invoke(
            app,
            [
                "revise",
                "--apply-patch",
                str(patch_file),
                "--base-url",
                "http://127.0.0.1:11434/v1",
            ],
        )
        assert r3.exit_code == 2

    def test_extract_and_revise_vlm_propagate_enhance_to_recognition_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        video = tmp_path / "dummy.mp4"
        video.write_bytes(b"00")
        captured: list[AppConfig] = []

        class _StubPipeline:
            def __init__(self, cfg: AppConfig, **_kwargs: object) -> None:
                captured.append(cfg)

            def extract(self, *_args: object, **_kwargs: object) -> None:
                raise RuntimeError("stop-after-capture")

            def revise_with_vlm(self, *_args: object, **_kwargs: object) -> None:
                raise RuntimeError("stop-after-capture")

        monkeypatch.setattr("video_scribe.cli.VideoScribePipeline", _StubPipeline)

        runner.invoke(
            app,
            [
                "extract",
                str(video),
                "--provider",
                "ollama",
                "--enhance",
                "on",
            ],
        )
        assert len(captured) == 1
        assert captured[0].recognition.provider == "ollama"
        assert captured[0].recognition.photo_enhance == "on"

        review_file = tmp_path / "review.json"
        review_file.write_text("{}", encoding="utf-8")
        runner.invoke(
            app,
            [
                "revise",
                "--vlm",
                "--review",
                str(review_file),
                "--provider",
                "lmstudio",
                "--enhance",
                "off",
            ],
        )
        assert len(captured) == 2
        assert captured[1].recognition.provider == "lmstudio"
        assert captured[1].recognition.photo_enhance == "off"
