"""Canonical VLM provider names and Studio presets (pure standard-library leaf).

This module deliberately imports nothing from :mod:`video_scribe` so that both the
CLI/runtime configuration layer and the Web Studio settings layer can share one
definition without circular imports.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

ProviderName = Literal[
    "openai_compatible", "ollama", "lmstudio", "vllm", "llama_cpp", "sidecar"
]

PROVIDER_NAMES: tuple[str, ...] = (
    "openai_compatible",
    "ollama",
    "lmstudio",
    "vllm",
    "llama_cpp",
    "sidecar",
)

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "openai_compatible": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "batch_size_scroll": 4,
        "batch_size_page": 6,
        "concurrency": 4,
        "use_sequential_anchor": False,
        "request_timeout_sec": 120.0,
        "image_detail": "high",
    },
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5vl:7b",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "auto",
    },
    "lmstudio": {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "qwen2.5-vl-7b-instruct",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "auto",
    },
    "vllm": {
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "Qwen/Qwen2.5-VL-7B-Instruct",
        "batch_size_scroll": 2,
        "batch_size_page": 2,
        "concurrency": 2,
        "use_sequential_anchor": False,
        "request_timeout_sec": 300.0,
        "image_detail": "auto",
    },
    "llama_cpp": {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "local-vlm",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "omit",
    },
    "sidecar": {
        "base_url": "http://127.0.0.1:8100",
        "model": "sidecar-ocr",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "omit",
    },
}

STUDIO_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "qwen",
        "group": "cloud",
        "label": "通义千问 Qwen（阿里云百炼 · 推荐）",
        "provider": "openai_compatible",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "requires_key": True,
        "key_url": "https://bailian.console.aliyun.com/?apiKey=1",
        "models": [
            "qwen-vl-max",
            "qwen-vl-plus",
            "qwen2.5-vl-72b-instruct",
            "qwen2.5-vl-7b-instruct",
        ],
    },
    {
        "id": "zhipu",
        "group": "cloud",
        "label": "智谱清言 GLM（BigModel）",
        "provider": "openai_compatible",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "requires_key": True,
        "key_url": "https://open.bigmodel.cn/usercenter/apikeys",
        "models": ["glm-4.5v", "glm-4v-plus", "glm-4v-flash"],
    },
    {
        "id": "volcengine",
        "group": "cloud",
        "label": "豆包 / 火山方舟（Volcengine Ark）",
        "provider": "openai_compatible",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "requires_key": True,
        "key_url": "https://console.volcengine.com/ark/region:ark+cn-beijing/apiKey",
        "models": [
            "doubao-1-5-vision-pro-32k-250115",
            "doubao-1-5-thinking-vision-pro-250428",
        ],
    },
    {
        "id": "siliconflow",
        "group": "cloud",
        "label": "硅基流动 SiliconFlow（国内多模型聚合）",
        "provider": "openai_compatible",
        "base_url": "https://api.siliconflow.cn/v1",
        "requires_key": True,
        "key_url": "https://cloud.siliconflow.cn/account/ak",
        "models": [
            "Qwen/Qwen2.5-VL-72B-Instruct",
            "Qwen/Qwen2.5-VL-32B-Instruct",
            "Pro/Qwen/Qwen2.5-VL-7B-Instruct",
        ],
    },
    {
        "id": "moonshot",
        "group": "cloud",
        "label": "月之暗面 Kimi（Moonshot）",
        "provider": "openai_compatible",
        "base_url": "https://api.moonshot.cn/v1",
        "requires_key": True,
        "key_url": "https://platform.moonshot.cn/console/api-keys",
        "models": [
            "moonshot-v1-8k-vision-preview",
            "moonshot-v1-32k-vision-preview",
            "kimi-latest",
        ],
    },
    {
        "id": "stepfun",
        "group": "cloud",
        "label": "阶跃星辰 StepFun",
        "provider": "openai_compatible",
        "base_url": "https://api.stepfun.com/v1",
        "requires_key": True,
        "key_url": "https://platform.stepfun.com/interface-key",
        "models": ["step-1o-turbo-vision", "step-1v-8k", "step-1v-32k"],
    },
    {
        "id": "hunyuan",
        "group": "cloud",
        "label": "腾讯混元 Hunyuan",
        "provider": "openai_compatible",
        "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "requires_key": True,
        "key_url": "https://console.cloud.tencent.com/hunyuan/api-key",
        "models": ["hunyuan-vision", "hunyuan-turbos-vision"],
    },
    {
        "id": "gemini",
        "group": "cloud",
        "label": "Google Gemini（官方兼容接口）",
        "provider": "openai_compatible",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "requires_key": True,
        "key_url": "https://aistudio.google.com/apikey",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
    },
    {
        "id": "openai",
        "group": "cloud",
        "label": "OpenAI",
        "provider": "openai_compatible",
        "base_url": "https://api.openai.com/v1",
        "requires_key": True,
        "key_url": "https://platform.openai.com/api-keys",
        "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1"],
    },
    {
        "id": "openrouter",
        "group": "cloud",
        "label": "OpenRouter（海外多模型聚合）",
        "provider": "openai_compatible",
        "base_url": "https://openrouter.ai/api/v1",
        "requires_key": True,
        "key_url": "https://openrouter.ai/keys",
        "models": [
            "google/gemini-2.5-flash",
            "openai/gpt-4o-mini",
            "qwen/qwen2.5-vl-72b-instruct",
            "anthropic/claude-sonnet-4",
        ],
    },
    {
        "id": "opencode_zen",
        "group": "cloud",
        "label": "OpenCode Zen（官方多模型网关）",
        "provider": "openai_compatible",
        "base_url": "https://opencode.ai/zen/v1",
        "requires_key": True,
        "key_url": "https://opencode.ai/auth",
        "models": [
            "kimi-k2.5",
            "gemini-2.5-flash",
            "gpt-4o-mini",
        ],
    },
    {
        "id": "opencode_go",
        "group": "cloud",
        "label": "OpenCode Go（订阅套餐）",
        "provider": "openai_compatible",
        "base_url": "https://opencode.ai/zen/go/v1",
        "requires_key": True,
        "key_url": "https://opencode.ai/auth",
        "models": [
            "kimi-k2.5",
            "glm-5",
            "minimax-m2.5",
        ],
    },
    {
        "id": "xai",
        "group": "cloud",
        "label": "xAI Grok",
        "provider": "openai_compatible",
        "base_url": "https://api.x.ai/v1",
        "requires_key": True,
        "key_url": "https://console.x.ai/",
        "models": ["grok-2-vision-1212"],
    },
    {
        "id": "groq",
        "group": "cloud",
        "label": "Groq（超低延迟）",
        "provider": "openai_compatible",
        "base_url": "https://api.groq.com/openai/v1",
        "requires_key": True,
        "key_url": "https://console.groq.com/keys",
        "models": [
            "meta-llama/llama-4-scout-17b-16e-instruct",
            "meta-llama/llama-4-maverick-17b-128e-instruct",
        ],
    },
    {
        "id": "together",
        "group": "cloud",
        "label": "Together AI",
        "provider": "openai_compatible",
        "base_url": "https://api.together.xyz/v1",
        "requires_key": True,
        "key_url": "https://api.together.xyz/settings/api-keys",
        "models": [
            "Qwen/Qwen2.5-VL-72B-Instruct",
            "meta-llama/Llama-4-Maverick-17B-128E-Instruct-FP8",
        ],
    },
    {
        "id": "deepseek",
        "group": "cloud",
        "label": "DeepSeek",
        "provider": "openai_compatible",
        "base_url": "https://api.deepseek.com/v1",
        "requires_key": True,
        "key_url": "https://platform.deepseek.com/api_keys",
        "models": ["deepseek-chat"],
    },
    {
        "id": "custom",
        "group": "cloud",
        "label": "自定义 OpenAI 兼容 / 中转站（OneAPI · NewAPI）",
        "provider": "openai_compatible",
        "base_url": "",
        "requires_key": True,
        "models": [],
    },
    {
        "id": "ollama",
        "group": "local",
        "label": "Ollama",
        "provider": "ollama",
        "base_url": PROVIDER_PRESETS["ollama"]["base_url"],
        "requires_key": False,
        "app_name": "Ollama",
        "models": [PROVIDER_PRESETS["ollama"]["model"], "qwen3-vl:8b-instruct"],
    },
    {
        "id": "lmstudio",
        "group": "local",
        "label": "LM Studio",
        "provider": "lmstudio",
        "base_url": PROVIDER_PRESETS["lmstudio"]["base_url"],
        "requires_key": False,
        "app_name": "LM Studio",
        "models": [PROVIDER_PRESETS["lmstudio"]["model"]],
    },
    {
        "id": "vllm",
        "group": "local",
        "label": "vLLM",
        "provider": "vllm",
        "base_url": PROVIDER_PRESETS["vllm"]["base_url"],
        "requires_key": False,
        "app_name": "vLLM",
        "models": [PROVIDER_PRESETS["vllm"]["model"]],
    },
    {
        "id": "llama_cpp",
        "group": "local",
        "label": "llama.cpp",
        "provider": "llama_cpp",
        "base_url": PROVIDER_PRESETS["llama_cpp"]["base_url"],
        "requires_key": False,
        "app_name": "llama.cpp",
        "models": [PROVIDER_PRESETS["llama_cpp"]["model"]],
    },
    {
        "id": "sidecar",
        "group": "ocr",
        "label": "MinerU / PaddleOCR-VL Sidecar",
        "provider": "sidecar",
        "base_url": PROVIDER_PRESETS["sidecar"]["base_url"],
        "requires_key": False,
        "app_name": "MinerU / PaddleOCR-VL",
        "models": [PROVIDER_PRESETS["sidecar"]["model"]],
    },
)

PRESETS_BY_ID: dict[str, dict[str, Any]] = {
    entry["id"]: entry for entry in STUDIO_PRESETS
}

PROVIDER_OR_PRESET_NAMES: tuple[str, ...] = tuple(
    dict.fromkeys((*PROVIDER_NAMES, *PRESETS_BY_ID.keys()))
)


@dataclass(frozen=True)
class PresetResolution:
    """Resolved provider + optional preset alias details."""

    provider: ProviderName
    preset_id: str | None
    base_url: str | None
    model: str | None
    runtime_defaults: Mapping[str, Any]


def resolve_provider_or_preset(raw: str) -> PresetResolution:
    """Resolve a canonical provider name or a Studio preset id."""
    if not isinstance(raw, str):
        raise ValueError(f"provider must be a string, got {type(raw).__name__}")
    key = raw.strip().lower().replace("-", "_")
    if key in PROVIDER_PRESETS:
        runtime = PROVIDER_PRESETS[key]
        return PresetResolution(
            provider=key,  # type: ignore[arg-type]
            preset_id=(key if key in PRESETS_BY_ID else None),
            base_url=runtime["base_url"],
            model=runtime["model"],
            runtime_defaults=runtime,
        )
    entry = PRESETS_BY_ID.get(key)
    if entry is not None:
        provider = entry["provider"]
        base_url = str(entry.get("base_url") or "").strip() or None
        models = entry.get("models") or []
        model = str(models[0]).strip() if models else None
        return PresetResolution(
            provider=provider,  # type: ignore[arg-type]
            preset_id=entry["id"],
            base_url=base_url,
            model=model or None,
            runtime_defaults=PROVIDER_PRESETS[provider],
        )
    supported = ", ".join(PROVIDER_OR_PRESET_NAMES)
    raise ValueError(
        f"unknown VLM provider or preset {raw!r}; supported: {supported}"
    )
