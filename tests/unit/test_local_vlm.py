"""Unit tests for Phase 7.1 local OpenAI-compatible VLM backends and check-vlm."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import (
    PROVIDER_PRESETS,
    RecognitionConfig,
    load_config,
)
from video_scribe.recognition.openai_vlm import (
    OpenAIVLMRecognizer,
    SyncOpenAIBoundaryArbiter,
    VLMHealthCheck,
    VLMResponseError,
    build_auth_headers,
    check_vlm_endpoint,
    is_local_endpoint,
    recognition_is_configured,
)
from video_scribe.revision import OpenAIBlockReviser, RevisionRequest
from video_scribe.schemas.document_ir import BlockType, DocumentBlock
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord

runner = CliRunner()


def _make_keyframe(tmp_path: Path, name: str = "kf_00000.png") -> KeyframeRecord:
    path = tmp_path / name
    img = Image.new("RGB", (128, 96), color=(240, 240, 240))
    img.save(path, format="PNG")
    return KeyframeRecord(
        frame_id=Path(name).stem,
        seq_index=0,
        timestamp_sec=1.0,
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(path),
        width=128,
        height=96,
    )


class TestLoopbackDetection:
    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:11434/v1",
            "https://localhost/v1",
            "HTTP://LOCALHOST:11434/v1/",
            "http://127.0.0.1:11434/v1",
            "http://127.0.1.1:8000/v1",
            "http://[::1]:1234/v1",
            "  http://127.0.0.1:8080/v1  ",
        ],
    )
    def test_accepts_true_loopback(self, url: str) -> None:
        assert is_local_endpoint(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "https://api.openai.com/v1",
            "http://localhost.evil.com/v1",
            "http://evil.com/localhost",
            "http://127.0.0.1.evil.com/v1",
            "http://user:pass@127.0.0.1:11434/v1",
            "http://user@localhost:11434/v1",
            "http://0.0.0.0:11434/v1",
            "ftp://localhost:11434/v1",
            "http://[::1",
            "not-a-url",
        ],
    )
    def test_rejects_non_loopback_or_malformed(self, url: str) -> None:
        assert is_local_endpoint(url) is False

    def test_recognition_is_configured_checks_url_not_just_provider(self) -> None:
        local_cfg = RecognitionConfig(provider="ollama")
        assert recognition_is_configured(local_cfg) is True

        remote_ollama = RecognitionConfig(
            provider="ollama",
            base_url="https://remote-ollama.example.com/v1",
            api_key="",
        )
        assert recognition_is_configured(remote_ollama) is False

        remote_with_key = RecognitionConfig(
            provider="ollama",
            base_url="https://remote-ollama.example.com/v1",
            api_key="sk-test",
        )
        assert recognition_is_configured(remote_with_key) is True

    def test_build_auth_headers_omits_empty_authorization(self) -> None:
        local_cfg = RecognitionConfig(provider="ollama", api_key="")
        headers = build_auth_headers(local_cfg)
        assert headers == {"Content-Type": "application/json"}
        assert "Authorization" not in headers

        keyed_cfg = RecognitionConfig(provider="ollama", api_key="  tok-123  ")
        assert build_auth_headers(keyed_cfg)["Authorization"] == "Bearer tok-123"


class TestPresetsAndConfigLayering:
    @pytest.mark.parametrize("provider", list(PROVIDER_PRESETS))
    def test_direct_model_fills_preset_defaults(self, provider: str) -> None:
        cfg = RecognitionConfig(provider=provider)  # type: ignore[arg-type]
        preset = PROVIDER_PRESETS[provider]
        for field_name, expected in preset.items():
            assert getattr(cfg, field_name) == expected

    def test_direct_model_preserves_explicit_overrides(self) -> None:
        cfg = RecognitionConfig(
            provider="  VLLM ",  # type: ignore[arg-type]
            model="custom/qwen3-vl",
            batch_size_scroll=4,
        )
        assert cfg.provider == "vllm"
        assert cfg.base_url == "http://127.0.0.1:8000/v1"
        assert cfg.model == "custom/qwen3-vl"
        assert cfg.batch_size_scroll == 4

    def test_invalid_provider_rejected(self) -> None:
        with pytest.raises(ValidationError):
            RecognitionConfig(provider="bogus_backend")  # type: ignore[arg-type]

    def test_load_config_cli_provider_overrides_default_yaml_cloud_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in (
            "VIDEO_SCRIBE_VLM_PROVIDER",
            "VIDEO_SCRIBE_VLM_BASE_URL",
            "VIDEO_SCRIBE_VLM_API_KEY",
            "VIDEO_SCRIBE_VLM_MODEL",
        ):
            monkeypatch.delenv(var, raising=False)

        cfg = load_config(recognition_overrides={"provider": "ollama"})
        assert cfg.recognition.provider == "ollama"
        assert cfg.recognition.base_url == "http://127.0.0.1:11434/v1"
        assert cfg.recognition.model == "qwen2.5vl:7b"
        assert cfg.recognition.batch_size_scroll == 1
        assert cfg.recognition.use_sequential_anchor is True
        assert cfg.recognition.image_detail == "auto"

    def test_load_config_layering_user_yaml_env_cli(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in (
            "VIDEO_SCRIBE_VLM_PROVIDER",
            "VIDEO_SCRIBE_VLM_BASE_URL",
            "VIDEO_SCRIBE_VLM_API_KEY",
            "VIDEO_SCRIBE_VLM_MODEL",
        ):
            monkeypatch.delenv(var, raising=False)

        user_yaml = tmp_path / "user.yaml"
        user_yaml.write_text(
            "recognition:\n"
            "  provider: ollama\n"
            "  model: yaml-model\n"
            "  batch_size_scroll: 2\n",
            encoding="utf-8",
        )
        cfg_yaml = load_config(user_yaml)
        assert cfg_yaml.recognition.provider == "ollama"
        assert cfg_yaml.recognition.base_url == "http://127.0.0.1:11434/v1"
        assert cfg_yaml.recognition.model == "yaml-model"
        assert cfg_yaml.recognition.batch_size_scroll == 2

        monkeypatch.setenv("VIDEO_SCRIBE_VLM_MODEL", "env-model")
        cfg_env = load_config(user_yaml)
        assert cfg_env.recognition.model == "env-model"

        cfg_cli = load_config(
            user_yaml,
            recognition_overrides={"model": "cli-model", "photo_enhance": "on"},
        )
        assert cfg_cli.recognition.model == "cli-model"
        assert cfg_cli.recognition.photo_enhance == "on"

    def test_bundled_local_ollama_yaml_loads_cleanly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in (
            "VIDEO_SCRIBE_VLM_PROVIDER",
            "VIDEO_SCRIBE_VLM_BASE_URL",
            "VIDEO_SCRIBE_VLM_API_KEY",
            "VIDEO_SCRIBE_VLM_MODEL",
        ):
            monkeypatch.delenv(var, raising=False)

        template = Path("config/local_ollama.yaml")
        assert template.is_file()
        cfg = load_config(template)
        assert cfg.recognition.provider == "ollama"
        assert is_local_endpoint(cfg.recognition.base_url) is True


class TestLocalClientsAndImageDetail:
    def test_local_vlm_recognizer_no_auth_header_zero_cost_and_omit_detail(
        self, tmp_path: Path
    ) -> None:
        keyframe = _make_keyframe(tmp_path)
        original_bytes = Path(keyframe.image_path).read_bytes()
        seen_headers: dict[str, str] = {}
        seen_payload: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen_headers.update(dict(request.headers))
            seen_payload.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "blocks": [
                                            {"type": "paragraph", "text": "Local OCR output"}
                                        ]
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 120},
                },
            )

        cfg = RecognitionConfig(provider="llama_cpp", photo_enhance="on")
        recognizer = OpenAIVLMRecognizer(
            cfg,
            transport=httpx.MockTransport(handler),
        )
        assert recognizer._ensure_api_key() == ""

        result = asyncio.run(recognizer.recognize_batch("batch_0000", 0, [keyframe]))
        asyncio.run(recognizer.aclose())

        assert "authorization" not in {k.lower() for k in seen_headers}
        assert result.cost_usd == 0.0
        assert len(result.blocks) == 1
        assert result.blocks[0].text == "Local OCR output"
        # image_detail="omit" omits the "detail" key inside image_url.
        user_content = seen_payload["messages"][1]["content"]
        image_parts = [p for p in user_content if p.get("type") == "image_url"]
        assert len(image_parts) == 1
        assert "detail" not in image_parts[0]["image_url"]
        # Keyframe file on disk remains byte-for-byte untouched.
        assert Path(keyframe.image_path).read_bytes() == original_bytes

    def test_remote_recognizer_still_requires_api_key(self) -> None:
        cfg = RecognitionConfig(
            provider="openai_compatible",
            base_url="https://api.openai.com/v1",
            api_key="",
        )
        recognizer = OpenAIVLMRecognizer(cfg)
        with pytest.raises(VLMResponseError):
            recognizer._ensure_api_key()

    def test_local_boundary_arbiter_and_block_reviser_work_without_key(
        self, tmp_path: Path
    ) -> None:
        keyframe = _make_keyframe(tmp_path)
        arbiter_headers: dict[str, str] = {}

        def arbiter_handler(request: httpx.Request) -> httpx.Response:
            arbiter_headers.update(dict(request.headers))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "blocks": [
                                            {"type": "paragraph", "text": "Merged seam"}
                                        ],
                                        "detail": "ok",
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        cfg = RecognitionConfig(provider="ollama")
        arbiter = SyncOpenAIBoundaryArbiter(
            cfg, transport=httpx.MockTransport(arbiter_handler)
        )
        left = [DocumentBlock(block_type=BlockType.PARAGRAPH, text="Left part")]
        right = [DocumentBlock(block_type=BlockType.PARAGRAPH, text="Right part")]
        merged, detail = arbiter(left, right)
        arbiter.close()
        assert "authorization" not in {k.lower() for k in arbiter_headers}
        assert len(merged) == 1 and merged[0].text == "Merged seam"
        assert detail == "ok"

        reviser_headers: dict[str, str] = {}
        reviser_payload: dict[str, Any] = {}

        def reviser_handler(request: httpx.Request) -> httpx.Response:
            reviser_headers.update(dict(request.headers))
            reviser_payload.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "action": "update",
                                        "fields": {"text": "Fixed by local VLM"},
                                        "reason": "local fix",
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(reviser_handler))
        reviser = OpenAIBlockReviser(
            RecognitionConfig(provider="llama_cpp"), client=client
        )
        patch = reviser(
            RevisionRequest(
                job_id="job_1",
                block_id="blk_00001",
                status="flagged",
                review_note="Fix typo",
                block=DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.PARAGRAPH,
                    text="Old text",
                ),
                keyframe_paths=[Path(keyframe.image_path)],
            )
        )
        reviser.close()
        assert "authorization" not in {k.lower() for k in reviser_headers}
        assert patch.fields is not None and patch.fields.text == "Fixed by local VLM"
        user_content = reviser_payload["messages"][1]["content"]
        image_parts = [p for p in user_content if p.get("type") == "image_url"]
        assert len(image_parts) == 1
        assert "detail" not in image_parts[0]["image_url"]


class TestHealthCheckAndCli:
    def test_full_list_matching_before_truncation_and_bidirectional_latest(self) -> None:
        models_60 = [{"id": f"model-{i:02d}"} for i in range(57)] + [
            {"id": "qwen2.5vl:latest"},
            {"id": "model-58"},
            {"id": "model-59"},
        ]

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": models_60})

        cfg = RecognitionConfig(provider="ollama", model="qwen2.5vl")
        res = check_vlm_endpoint(cfg, transport=httpx.MockTransport(handler))
        assert res.configured is True
        assert res.reachable is True
        assert res.model_found is True
        assert len(res.available_models) == 50

        # Reverse direction: config asks for :latest, server lists bare name.
        def handler_bare(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"models": [{"name": "qwen2.5vl"}]})

        cfg_latest = RecognitionConfig(provider="ollama", model="qwen2.5vl:latest")
        res2 = check_vlm_endpoint(cfg_latest, transport=httpx.MockTransport(handler_bare))
        assert res2.model_found is True

    @pytest.mark.parametrize(
        ("status_code", "expected_reachable"),
        [(401, True), (403, True), (404, True), (503, False)],
    )
    def test_http_status_mapping(
        self, status_code: int, expected_reachable: bool
    ) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text="error body")

        cfg = RecognitionConfig(provider="ollama", api_key="sk-secret-value")
        res = check_vlm_endpoint(cfg, transport=httpx.MockTransport(handler))
        assert res.reachable is expected_reachable
        assert res.model_found is None
        assert "sk-secret-value" not in (res.error or "")
        assert "sk-secret-value" not in (res.hint or "")

    def test_unconfigured_remote_returns_without_network(self) -> None:
        called = False

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, json={"data": []})

        cfg = RecognitionConfig(
            provider="openai_compatible",
            base_url="https://api.openai.com/v1",
            api_key="",
        )
        res = check_vlm_endpoint(cfg, transport=httpx.MockTransport(handler))
        assert called is False
        assert res.configured is False
        assert res.reachable is False
        assert res.hint

    def test_cli_check_vlm_json_on_exit_0_and_exit_1_and_invalid_provider_exit_2(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bad = runner.invoke(app, ["check-vlm", "--provider", "unknown", "--json"])
        assert bad.exit_code == 2

        monkeypatch.setattr(
            "video_scribe.cli.check_vlm_endpoint",
            lambda cfg, timeout_sec=10.0: VLMHealthCheck(
                provider=cfg.provider,
                base_url=cfg.base_url,
                model=cfg.model,
                is_local=True,
                configured=True,
                reachable=True,
                model_found=True,
                available_models=[cfg.model],
                latency_ms=12.5,
            ),
        )
        ok = runner.invoke(app, ["check-vlm", "--provider", "ollama", "--json"])
        assert ok.exit_code == 0
        payload_ok = json.loads(ok.stdout)
        assert payload_ok["provider"] == "ollama"
        assert payload_ok["reachable"] is True
        assert payload_ok["model_found"] is True

        monkeypatch.setattr(
            "video_scribe.cli.check_vlm_endpoint",
            lambda cfg, timeout_sec=10.0: VLMHealthCheck(
                provider=cfg.provider,
                base_url=cfg.base_url,
                model=cfg.model,
                is_local=True,
                configured=True,
                reachable=False,
                model_found=None,
                available_models=[],
                latency_ms=None,
                error="Connection refused",
                hint="Start ollama serve",
            ),
        )
        fail = runner.invoke(app, ["check-vlm", "--provider", "ollama", "--json"])
        assert fail.exit_code == 1
        payload_fail = json.loads(fail.stdout)
        assert payload_fail["reachable"] is False
        assert payload_fail["error"] == "Connection refused"
