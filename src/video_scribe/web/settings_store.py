"""Persistent Web Studio settings, key store, C-drive protection, and VLM diagnostics."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from PIL import Image

from video_scribe.config import PROVIDER_PRESETS, AppConfig, RecognitionConfig
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.recognition.openai_vlm import (
    _model_is_available,
    build_auth_headers,
    is_local_endpoint,
)
from video_scribe.recognition.sidecar import (
    _extract_models_from_payload,
    normalize_sidecar_root_url,
)

_GIB = 1024**3
_CRITICAL_FREE_BYTES = 5 * _GIB
_LOW_FREE_BYTES = 20 * _GIB
_SUGGEST_MIN_DELTA_BYTES = 50 * _GIB
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_ENV_KEY_NAME = "VIDEO_SCRIBE_VLM_API_KEY"
_ACTIVE_PROTECTED_STATUSES = frozenset(
    {
        "pending",
        "queued",
        "running",
        "scanning",
        "awaiting_pick",
        "extracting",
        "paused",
    }
)
_RECLAIMABLE_STATUSES = frozenset({"completed", "cancelled"})

_PLAIN_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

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


class SettingsValidationError(ValueError):
    """Structured settings validation error with plain-language i18n code."""

    def __init__(self, code: str, message: str, *, message_key: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message_key = message_key or code


class StorageValidationError(SettingsValidationError):
    """Structured storage validation error (invalid_path / not_writable)."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _abbreviate_home(path: Path) -> str:
    try:
        home = Path.home()
        rel = path.resolve().relative_to(home.resolve())
        rel_posix = rel.as_posix()
        return "~" if rel_posix == "." else f"~/{rel_posix}"
    except (OSError, ValueError, RuntimeError):
        return str(path)


def mask_key_hint(api_key: str | None) -> str | None:
    """Return a non-reversible masked hint for a stored API key."""
    cleaned = (api_key or "").strip()
    if not cleaned:
        return None
    if len(cleaned) >= 12:
        return f"{cleaned[:3]}****{cleaned[-4:]}"
    return "saved"


def vlm_fingerprint(
    group: str,
    preset: str,
    base_url: str,
    model: str,
    has_key: bool,
    key_version: int,
) -> str:
    """Short 12-char SHA-256 fingerprint (never reversible to the raw key)."""
    payload = "|".join(
        (
            group.strip().lower(),
            preset.strip().lower(),
            base_url.strip().rstrip("/"),
            model.strip(),
            "1" if has_key else "0",
            str(int(key_version)),
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _validate_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned or _CONTROL_CHARS_RE.search(cleaned):
        raise SettingsValidationError(
            "bad_url", "Service URL must start with http:// or https://"
        )
    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise SettingsValidationError("bad_url", "Invalid service URL") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise SettingsValidationError(
            "bad_url", "Service URL must start with http:// or https://"
        )
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise SettingsValidationError("bad_url", "Service URL must include a valid host")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise SettingsValidationError("bad_url", "Service URL has an invalid port") from exc
    return cleaned.rstrip("/")


def _atomic_write_text(path: Path, content: str, *, posix_mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if posix_mode is not None and os.name != "nt":
            os.chmod(tmp_path, posix_mode)
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
        if posix_mode is not None and os.name != "nt":
            os.chmod(path, posix_mode)
    finally:
        tmp_path.unlink(missing_ok=True)


def _infer_preset_from_config(rec: RecognitionConfig) -> tuple[str, str]:
    provider = rec.provider
    if provider == "sidecar":
        return "ocr", "sidecar"
    if provider in {"ollama", "lmstudio", "vllm", "llama_cpp"}:
        return "local", provider
    norm_url = rec.base_url.strip().rstrip("/").lower()
    for preset_id in ("openai", "deepseek", "qwen"):
        preset_url = PRESETS_BY_ID[preset_id]["base_url"].rstrip("/").lower()
        if norm_url == preset_url:
            return "cloud", preset_id
    return "cloud", "custom"


def _parse_env_key(env_path: Path) -> str:
    if not env_path.is_file():
        return ""
    try:
        raw = env_path.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, _, v = stripped.partition("=")
        if k.strip() == _ENV_KEY_NAME:
            val = v.strip()
            if len(val) >= 2 and (
                (val.startswith('"') and val.endswith('"'))
                or (val.startswith("'") and val.endswith("'"))
            ):
                try:
                    if val.startswith('"'):
                        return str(json.loads(val))
                except json.JSONDecodeError:
                    pass
                return val[1:-1]
            return val
    return ""


def _format_env_content(api_key: str) -> str:
    cleaned = (api_key or "").strip()
    if not cleaned:
        return "# Video-Scribe Studio secrets (do not share)\n"
    encoded = json.dumps(cleaned, ensure_ascii=False)
    return f"# Video-Scribe Studio secrets (do not share)\n{_ENV_KEY_NAME}={encoded}\n"


def _tiny_vision_png_data_uri() -> str:
    img = Image.new("RGB", (32, 32), color=(240, 240, 240))
    buf = BytesIO()
    img.save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _scrub_detail(text: str, secrets_list: Sequence[str]) -> str:
    cleaned = redact_secrets(text, list(secrets_list))
    try:
        home_str = str(Path.home())
        if home_str:
            cleaned = cleaned.replace(home_str, "~")
    except (OSError, RuntimeError):
        pass
    return cleaned[:500]


def _has_exception_in_chain(exc: BaseException, target_type: type[BaseException]) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, target_type):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _validate_plain_job_id(job_id: str) -> str:
    name = (job_id or "").strip()
    if (
        not name
        or name in {".", ".."}
        or name.startswith(".")
        or name in {"_uploads", "uploads"}
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or ":" in name
        or not _PLAIN_JOB_ID_RE.fullmatch(name)
    ):
        raise ValueError(f"Unsafe job id: {job_id!r}")
    return name


class StudioSettingsStore:
    """Atomic JSON + `.env` persistence for Studio VLM and storage settings."""

    def __init__(
        self,
        *,
        config_dir: Path | None = None,
        config_path: Path | None = None,
        work_root: Path | None = None,
    ) -> None:
        if config_path is not None:
            cp = Path(config_path)
            if cp.suffix.lower() == ".json":
                self._config_dir = cp.parent
                self._settings_path = cp
            else:
                self._config_dir = cp
                self._settings_path = cp / "studio_settings.json"
        elif config_dir is not None:
            self._config_dir = Path(config_dir)
            self._settings_path = self._config_dir / "studio_settings.json"
        elif work_root is not None:
            self._config_dir = Path(work_root).resolve().parent
            self._settings_path = self._config_dir / "studio_settings.json"
        else:
            self._config_dir = Path.cwd()
            self._settings_path = self._config_dir / "studio_settings.json"

        self._env_path = self._config_dir / "studio.env"
        self._lock = threading.RLock()

    @property
    def config_dir(self) -> Path:
        return self._config_dir

    @property
    def settings_path(self) -> Path:
        return self._settings_path

    @property
    def env_path(self) -> Path:
        return self._env_path

    @property
    def config_path_hint(self) -> str:
        return _abbreviate_home(self._settings_path)

    def _read_settings_raw(self) -> dict[str, Any]:
        if not self._settings_path.is_file():
            return {}
        try:
            parsed = json.loads(self._settings_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _write_settings_raw(self, data: dict[str, Any]) -> None:
        # Never allow any raw api_key key inside studio_settings.json
        cleaned = json.loads(json.dumps(data))
        if isinstance(cleaned.get("vlm"), dict):
            cleaned["vlm"].pop("api_key", None)
        _atomic_write_text(
            self._settings_path,
            json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n",
        )

    def load_api_key(self, fallback_config: AppConfig | None = None) -> str:
        with self._lock:
            stored = _parse_env_key(self._env_path)
            if stored:
                return stored
            # If user explicitly cleared key in settings, do NOT fall back to env/base_config
            raw = self._read_settings_raw()
            vlm_raw = raw.get("vlm") if isinstance(raw.get("vlm"), dict) else {}
            if vlm_raw.get("key_cleared") is True:
                return ""
            if fallback_config is not None:
                cfg_key = (fallback_config.recognition.api_key or "").strip()
                if cfg_key:
                    return cfg_key
            env_vlm = os.environ.get(_ENV_KEY_NAME, "").strip()
            if env_vlm:
                return env_vlm
            fallback_prov = (
                fallback_config.recognition.provider
                if fallback_config
                else "openai_compatible"
            )
            provider = vlm_raw.get("provider") or fallback_prov
            base_url = (
                vlm_raw.get("base_url")
                or (fallback_config.recognition.base_url if fallback_config else "")
            )
            if provider != "sidecar" and not is_local_endpoint(str(base_url)):
                return os.environ.get("OPENAI_API_KEY", "").strip()
            return ""

    def load_storage_roots(self) -> tuple[Path | None, Path | None]:
        with self._lock:
            raw = self._read_settings_raw()
            storage = raw.get("storage")
            if not isinstance(storage, dict):
                return None, None
            work_raw = storage.get("work_root")
            out_raw = storage.get("output_root")
            work_p = Path(work_raw) if isinstance(work_raw, str) and work_raw.strip() else None
            out_p = Path(out_raw) if isinstance(out_raw, str) and out_raw.strip() else None
            return work_p, out_p

    def save_storage(self, work_root: Path, output_root: Path) -> None:
        with self._lock:
            raw = self._read_settings_raw()
            raw["storage"] = {
                "work_root": str(Path(work_root)),
                "output_root": str(Path(output_root)),
                "updated_at": _utc_now_iso(),
            }
            self._write_settings_raw(raw)

    def get_vlm_dict(self, base_config: AppConfig | None = None) -> dict[str, Any]:
        with self._lock:
            raw = self._read_settings_raw()
            vlm_raw = raw.get("vlm") if isinstance(raw.get("vlm"), dict) else {}
            rec = base_config.recognition if base_config is not None else RecognitionConfig()

            if vlm_raw:
                preset = str(vlm_raw.get("preset") or "custom").strip().lower()
                if preset not in PRESETS_BY_ID:
                    preset = "custom"
                preset_meta = PRESETS_BY_ID[preset]
                group = str(vlm_raw.get("group") or preset_meta["group"]).strip().lower()
                provider = str(preset_meta["provider"])
                raw_url = vlm_raw.get("base_url")
                base_url = str(
                    raw_url if raw_url is not None else preset_meta["base_url"]
                ).strip()
                default_model = (
                    preset_meta["models"][0] if preset_meta["models"] else rec.model
                )
                model = str(vlm_raw.get("model") or default_model).strip()
                key_version = int(vlm_raw.get("key_version") or 0)
            else:
                group, preset = _infer_preset_from_config(rec)
                preset_meta = PRESETS_BY_ID[preset]
                provider = rec.provider
                base_url = rec.base_url.strip()
                model = rec.model.strip()
                key_version = 0

            api_key = self.load_api_key(base_config)
            has_key = bool(api_key)
            key_hint = mask_key_hint(api_key)
            requires_key = bool(preset_meta.get("requires_key", True))
            if preset == "custom" and is_local_endpoint(base_url):
                requires_key = False
            configured = bool(
                base_url
                and model
                and (not requires_key or has_key or is_local_endpoint(base_url))
            )
            fp = vlm_fingerprint(group, preset, base_url, model, has_key, key_version)

            last_test = raw.get("last_test")
            if not isinstance(last_test, dict):
                last_test = None

            return {
                "group": group,
                "preset": preset,
                "provider": provider,
                "provider_label": preset_meta["label"],
                "base_url": base_url,
                "model": model,
                "has_key": has_key,
                "key_hint": key_hint,
                "configured": configured,
                "fingerprint": fp,
                "last_test": last_test,
            }

    def apply_to_recognition_config(self, rec: RecognitionConfig) -> RecognitionConfig:
        """Build an effective RecognitionConfig from persisted studio settings + studio.env."""
        vlm = self.get_vlm_dict(AppConfig(recognition=rec))
        api_key = self.load_api_key(AppConfig(recognition=rec))
        provider = vlm["provider"]
        base_url = vlm["base_url"] or PROVIDER_PRESETS[provider]["base_url"]
        model = vlm["model"] or PROVIDER_PRESETS[provider]["model"]
        if provider != rec.provider:
            return RecognitionConfig(
                provider=provider,  # type: ignore[arg-type]
                base_url=base_url,
                model=model,
                api_key=api_key,
            )
        return rec.model_copy(
            update={
                "base_url": base_url,
                "model": model,
                "api_key": api_key,
            }
        )

    def save_vlm(
        self,
        *,
        group: str | None = None,
        preset: str,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        clear_key: bool = False,
        base_config: AppConfig | None = None,
    ) -> dict[str, Any]:
        preset_id = (preset or "").strip().lower()
        if preset_id not in PRESETS_BY_ID:
            raise SettingsValidationError("invalid_preset", f"Unknown preset: {preset!r}")
        preset_meta = PRESETS_BY_ID[preset_id]
        resolved_group = (group or preset_meta["group"]).strip().lower()
        if resolved_group not in {"cloud", "local", "ocr"}:
            raise SettingsValidationError("invalid_preset", f"Invalid group: {resolved_group!r}")

        raw_url = (base_url if base_url is not None else preset_meta["base_url"]).strip()
        if not raw_url:
            raw_url = str(preset_meta["base_url"]).strip()
        validated_url = _validate_http_url(raw_url)

        resolved_model = (model or "").strip()
        if not resolved_model:
            raise SettingsValidationError("model_required", "Model name is required")

        with self._lock:
            raw = self._read_settings_raw()
            prev_vlm = raw.get("vlm") if isinstance(raw.get("vlm"), dict) else {}
            key_version = int(prev_vlm.get("key_version") or 0)
            old_key = _parse_env_key(self._env_path)
            if not old_key and base_config is not None and prev_vlm.get("key_cleared") is not True:
                old_key = (base_config.recognition.api_key or "").strip()

            new_key_input = (api_key or "").strip() if isinstance(api_key, str) else ""
            key_cleared = bool(prev_vlm.get("key_cleared", False))

            if clear_key:
                if old_key:
                    key_version += 1
                _atomic_write_text(self._env_path, _format_env_content(""), posix_mode=0o600)
                key_cleared = True
            elif new_key_input:
                if new_key_input != old_key:
                    key_version += 1
                _atomic_write_text(
                    self._env_path, _format_env_content(new_key_input), posix_mode=0o600
                )
                key_cleared = False

            raw["vlm"] = {
                "group": resolved_group,
                "preset": preset_id,
                "provider": preset_meta["provider"],
                "base_url": validated_url,
                "model": resolved_model,
                "key_version": key_version,
                "key_cleared": key_cleared,
                "updated_at": _utc_now_iso(),
            }
            self._write_settings_raw(raw)
            return self.get_vlm_dict(base_config)

    def record_last_test(self, diag: dict[str, Any]) -> None:
        with self._lock:
            raw = self._read_settings_raw()
            raw["last_test"] = {
                "ok": bool(diag.get("ok")),
                "code": str(diag.get("code") or "unknown"),
                "latency_ms": diag.get("latency_ms"),
                "at": _utc_now_iso(),
                "fingerprint": str(diag.get("fingerprint") or ""),
            }
            self._write_settings_raw(raw)

    def draft_fingerprint(
        self,
        *,
        group: str,
        preset: str,
        base_url: str,
        model: str,
        api_key: str | None = None,
        base_config: AppConfig | None = None,
    ) -> tuple[str, str, bool]:
        """Compute effective ``(fingerprint, effective_api_key, has_key)`` for a draft test."""
        with self._lock:
            raw = self._read_settings_raw()
            prev_vlm = raw.get("vlm") if isinstance(raw.get("vlm"), dict) else {}
            key_version = int(prev_vlm.get("key_version") or 0)
            stored_key = self.load_api_key(base_config)
            input_key = (api_key or "").strip() if isinstance(api_key, str) else ""
            if input_key:
                effective_key = input_key
                effective_version = key_version + (1 if input_key != stored_key else 0)
            else:
                effective_key = stored_key
                effective_version = key_version
            has_key = bool(effective_key)
            fp = vlm_fingerprint(
                group, preset, base_url, model, has_key, effective_version
            )
            return fp, effective_key, has_key


# ------------------------------------------------------------------ Storage & C-Drive Protection


def _disk_level(free_bytes: int, total_bytes: int) -> str:
    pct = (free_bytes / total_bytes) if total_bytes > 0 else 0.0
    if free_bytes < _CRITICAL_FREE_BYTES or pct < 0.05:
        return "critical"
    if free_bytes < _LOW_FREE_BYTES or pct < 0.10:
        return "low"
    return "ok"


def _enumerate_raw_drives() -> list[dict[str, Any]]:
    drives: list[dict[str, Any]] = []
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        bitmask = int(kernel32.GetLogicalDrives())
        sys_drive = (os.environ.get("SystemDrive") or "C:").strip().rstrip("\\/").upper() + "\\"
        vol_buf = ctypes.create_unicode_buffer(261)
        for idx in range(26):
            if not (bitmask & (1 << idx)):
                continue
            root = f"{chr(65 + idx)}:\\"
            dtype = int(kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)))
            if dtype == 3:
                kind = "fixed"
            elif dtype == 2:
                kind = "removable"
            elif dtype == 4:
                kind = "network"
            elif dtype == 5:
                kind = "optical"
            else:
                kind = "other"
            try:
                usage = shutil.disk_usage(root)
            except OSError:
                continue
            label = ""
            try:
                vol_buf.value = ""
                ok = kernel32.GetVolumeInformationW(
                    ctypes.c_wchar_p(root), vol_buf, 261, None, None, None, None, 0
                )
                if ok:
                    label = vol_buf.value
            except Exception:
                label = ""
            is_system = root.upper() == sys_drive
            writable = (
                kind in {"fixed", "removable"}
                and os.path.isdir(root)
                and os.access(root, os.W_OK)
            )
            drives.append(
                {
                    "root": root,
                    "label": label or ("System" if is_system else "Local Disk"),
                    "total_bytes": int(usage.total),
                    "free_bytes": int(usage.free),
                    "is_system": is_system,
                    "kind": kind,
                    "writable": bool(writable),
                    "level": _disk_level(int(usage.free), int(usage.total)),
                }
            )
        return drives

    candidates: list[tuple[str, bool, str]] = [("/", True, "System")]
    for mount_parent, _kind in ((Path("/Volumes"), "fixed"), (Path("/mnt"), "fixed")):
        if mount_parent.is_dir():
            try:
                for child in sorted(mount_parent.iterdir()):
                    if child.is_dir() and os.path.ismount(child):
                        candidates.append((str(child), False, child.name))
            except OSError:
                pass
    seen_devs: set[int] = set()
    for root_str, is_sys, label in candidates:
        try:
            st = os.stat(root_str)
            if st.st_dev in seen_devs:
                continue
            seen_devs.add(st.st_dev)
            usage = shutil.disk_usage(root_str)
        except OSError:
            continue
        drives.append(
            {
                "root": root_str,
                "label": label,
                "total_bytes": int(usage.total),
                "free_bytes": int(usage.free),
                "is_system": is_sys,
                "kind": "fixed",
                "writable": os.access(root_str, os.W_OK),
                "level": _disk_level(int(usage.free), int(usage.total)),
            }
        )
    return drives


def _match_drive_for_path(path: Path, drives: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    resolved = str(path.resolve()) if path.exists() else str(path)
    norm_res = resolved.casefold()
    best: dict[str, Any] | None = None
    best_len = -1
    for d in drives:
        root_cf = str(d["root"]).casefold()
        if os.name == "nt" or "\\" in root_cf or ":" in root_cf:
            if norm_res.startswith(root_cf.rstrip("\\")) and len(root_cf) > best_len:
                best = d
                best_len = len(root_cf)
        else:
            is_under = (
                norm_res == root_cf
                or norm_res.startswith(root_cf.rstrip("/") + "/")
                or root_cf == "/"
            )
            if is_under and len(root_cf) > best_len:
                best = d
                best_len = len(root_cf)
    return best


def _dir_size_bytes(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    total = 0
    try:
        for entry in directory.rglob("*"):
            if entry.is_file() and not entry.is_symlink():
                try:
                    total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _join_suggested_data_dir(drive_root: str, leaf: str) -> str:
    if os.name == "nt" or "\\" in drive_root:
        base = drive_root.rstrip("\\/") + "\\"
        return f"{base}VideoScribeData\\{leaf}"
    return str(Path(drive_root) / "VideoScribeData" / leaf)


def list_storage_drives(
    work_root: Path,
    output_root: Path,
    *,
    locked: bool = False,
    drives_override: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Enumerate local drives, active root health, and C-drive protection hint."""
    drives = (
        [dict(d) for d in drives_override]
        if drives_override is not None
        else _enumerate_raw_drives()
    )
    for d in drives:
        if "level" not in d:
            d["level"] = _disk_level(int(d["free_bytes"]), int(d["total_bytes"]))

    work_p = Path(work_root)
    out_p = Path(output_root)
    work_drive = _match_drive_for_path(work_p, drives)
    out_drive = _match_drive_for_path(out_p, drives)

    roots_payload = {
        "work_root": {
            "path": str(work_p),
            "drive": work_drive["root"] if work_drive else None,
            "exists": work_p.is_dir(),
            "writable": bool(work_p.is_dir() and os.access(work_p, os.W_OK))
            if work_p.exists()
            else bool(work_drive and work_drive.get("writable")),
            "cache_bytes": _dir_size_bytes(work_p),
        },
        "output_root": {
            "path": str(out_p),
            "drive": out_drive["root"] if out_drive else None,
            "exists": out_p.is_dir(),
            "writable": bool(out_p.is_dir() and os.access(out_p, os.W_OK))
            if out_p.exists()
            else bool(out_drive and out_drive.get("writable")),
        },
    }

    hint: str | None = None
    suggestion: dict[str, str] | None = None

    active_drives = [d for d in (work_drive, out_drive) if d is not None]
    if any(d.get("level") == "critical" for d in active_drives):
        hint = "critical"
    else:
        sys_active = next((d for d in active_drives if d.get("is_system")), None)
        if sys_active is not None:
            sys_free = int(sys_active["free_bytes"])
            candidates = [
                d
                for d in drives
                if not d.get("is_system")
                and d.get("kind") == "fixed"
                and d.get("writable")
                and int(d["free_bytes"]) >= 3 * sys_free
                and (int(d["free_bytes"]) - sys_free) >= _SUGGEST_MIN_DELTA_BYTES
            ]
            if candidates:
                best = max(candidates, key=lambda item: int(item["free_bytes"]))
                hint = "c_drive"
                suggestion = {
                    "drive": str(best["root"]),
                    "work_root": _join_suggested_data_dir(str(best["root"]), "work"),
                    "output_root": _join_suggested_data_dir(str(best["root"]), "output"),
                }

    return {
        "drives": drives,
        "roots": roots_payload,
        "suggestion": suggestion,
        "hint": hint,
        "locked": bool(locked),
    }


def validate_and_prepare_dir(path_str: str) -> Path:
    """Validate an absolute directory path, create it, and probe real write access."""
    if not isinstance(path_str, str):
        raise StorageValidationError(
            "invalid_path", "Directory path must be a string", message_key="st.err.invalid"
        )
    cleaned = path_str.strip()
    if not cleaned or _CONTROL_CHARS_RE.search(cleaned):
        raise StorageValidationError(
            "invalid_path",
            "Directory path must be non-empty without control characters",
            message_key="st.err.invalid",
        )
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        raise StorageValidationError(
            "invalid_path",
            f"Directory path must be absolute: {cleaned}",
            message_key="st.err.invalid",
        )
    if candidate.exists() and not candidate.is_dir():
        raise StorageValidationError(
            "invalid_path",
            f"Path exists and is not a directory: {cleaned}",
            message_key="st.err.invalid",
        )
    try:
        candidate.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageValidationError(
            "not_writable",
            f"Cannot create directory {cleaned}: {exc}",
            message_key="st.err.notWritable",
        ) from exc

    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".vs_probe_", dir=str(candidate))
        tmp_path = Path(tmp_name)
        try:
            os.write(fd, b"1")
        finally:
            os.close(fd)
            tmp_path.unlink(missing_ok=True)
    except OSError as exc:
        raise StorageValidationError(
            "not_writable",
            f"Directory is not writable {cleaned}: {exc}",
            message_key="st.err.notWritable",
        ) from exc

    return candidate.resolve()


def _default_os_open_dir(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)], stdin=subprocess.DEVNULL)
    else:
        subprocess.Popen(["xdg-open", str(path)], stdin=subprocess.DEVNULL)


def open_storage_target(
    target: str,
    *,
    work_root: Path,
    output_root: Path,
    job_id: str | None = None,
    opener: Callable[[Path], None] | None = None,
) -> Path:
    """Resolve a symbolic storage target safely and open it with the OS file manager."""
    if target not in {"work", "output", "job_output"}:
        raise ValueError(f"Unsupported storage target: {target!r}")
    if target == "work":
        resolved = Path(work_root).resolve()
    elif target == "output":
        resolved = Path(output_root).resolve()
    else:
        if not job_id:
            raise ValueError("job_id is required when target='job_output'")
        validated_id = _validate_plain_job_id(job_id)
        out_base = Path(output_root).resolve()
        resolved = (out_base / validated_id).resolve()
        if resolved == out_base or not resolved.is_relative_to(out_base):
            raise ValueError(f"Resolved job_output escapes output_root: {job_id!r}")

    if not resolved.is_dir():
        raise FileNotFoundError(f"Storage directory does not exist: {resolved}")

    fn = opener if opener is not None else _default_os_open_dir
    fn(resolved)
    return resolved


def inspect_reclaimable_cache(
    work_root: Path,
    *,
    older_than_days: int = 30,
    active_job_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Inspect work_root cache sizes without touching output_root, uploads, or active jobs."""
    if (
        isinstance(older_than_days, bool)
        or not isinstance(older_than_days, int)
        or older_than_days < 0
    ):
        raise ValueError("older_than_days must be a non-negative integer")

    work_base = Path(work_root).resolve()
    if not work_base.is_dir():
        return {
            "bytes": 0,
            "reclaimable_bytes": 0,
            "older_than_days": older_than_days,
            "reclaimable_jobs": [],
        }

    cutoff = time.time() - (older_than_days * 86400)
    protected_ids = active_job_ids or set()
    total_bytes = 0
    reclaimable_bytes = 0
    reclaimable_jobs: list[str] = []

    try:
        entries = sorted(work_base.iterdir(), key=lambda p: p.name)
    except OSError:
        entries = []

    for entry in entries:
        name = entry.name
        if entry.is_symlink() or not entry.is_dir():
            continue
        if name.startswith(".") or name in {"_uploads", "uploads"}:
            continue
        try:
            _validate_plain_job_id(name)
            resolved_entry = entry.resolve()
        except (ValueError, OSError, RuntimeError):
            continue
        if not resolved_entry.is_relative_to(work_base) or resolved_entry == work_base:
            continue

        entry_bytes = _dir_size_bytes(resolved_entry)
        total_bytes += entry_bytes

        if name in protected_ids:
            continue

        manifest_path = resolved_entry / "manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            continue
        try:
            raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(raw_manifest, dict):
            continue
        status = str(raw_manifest.get("status") or "").strip().lower()
        if status in _ACTIVE_PROTECTED_STATUSES or status not in _RECLAIMABLE_STATUSES:
            continue

        try:
            dir_mtime = resolved_entry.stat().st_mtime
            man_mtime = manifest_path.stat().st_mtime
        except OSError:
            continue
        effective_mtime = min(dir_mtime, man_mtime)
        if effective_mtime <= cutoff:
            reclaimable_bytes += entry_bytes
            reclaimable_jobs.append(name)

    return {
        "bytes": total_bytes,
        "reclaimable_bytes": reclaimable_bytes,
        "older_than_days": older_than_days,
        "reclaimable_jobs": reclaimable_jobs,
    }


def clean_reclaimable_cache(
    work_root: Path,
    *,
    older_than_days: int = 30,
    active_job_ids: set[str] | None = None,
    output_root: Path | None = None,
) -> dict[str, Any]:
    """Delete eligible completed/cancelled work dirs older than ``older_than_days``."""
    work_base = Path(work_root).resolve()
    if output_root is not None and Path(output_root).resolve() == work_base:
        # Never delete directories if output_root is configured identically to work_root.
        return {"freed_bytes": 0, "deleted_jobs": [], "older_than_days": older_than_days}

    inspection = inspect_reclaimable_cache(
        work_base,
        older_than_days=older_than_days,
        active_job_ids=active_job_ids,
    )
    freed_bytes = 0
    deleted_jobs: list[str] = []
    for job_name in inspection["reclaimable_jobs"]:
        candidate = (work_base / job_name).resolve()
        if not candidate.is_relative_to(work_base) or candidate == work_base:
            continue
        size_before = _dir_size_bytes(candidate)
        try:
            shutil.rmtree(candidate)
        except OSError:
            continue
        freed_bytes += size_before
        deleted_jobs.append(job_name)

    return {
        "freed_bytes": freed_bytes,
        "deleted_jobs": deleted_jobs,
        "older_than_days": older_than_days,
    }


# ------------------------------------------------------------------ Plain-Language VLM Diagnostics


def _diag_response(
    *,
    ok: bool,
    code: str,
    app_name: str,
    model: str,
    latency_ms: float | None,
    model_detected: str | None = None,
    models: Sequence[str] = (),
    supports_vision: bool | None = None,
    fingerprint: str = "",
    detail_safe: str = "",
) -> dict[str, Any]:
    latency_s = round(latency_ms / 1000.0, 2) if latency_ms is not None else None
    return {
        "ok": ok,
        "code": code,
        "message_key": f"diag.{code}",
        "params": {
            "app": app_name,
            "model": model,
            "latency": latency_s,
        },
        "latency_ms": latency_ms,
        "model_detected": model_detected,
        "models": list(models)[:50],
        "supports_vision": supports_vision,
        "fingerprint": fingerprint,
        "detail_safe": detail_safe,
    }


def _classify_transport_error(
    exc: BaseException,
    *,
    group: str,
    preset: str,
    base_url: str,
    secrets_list: Sequence[str],
) -> tuple[str, str]:
    detail = _scrub_detail(f"{type(exc).__name__}: {exc}", secrets_list)
    lowered = detail.lower()
    if isinstance(exc, httpx.TimeoutException) or _has_exception_in_chain(exc, TimeoutError):
        return "timeout", detail
    if _has_exception_in_chain(exc, ssl.SSLError) or any(
        tok in lowered for tok in ("ssl", "tls", "certificate verify", "wrong version number")
    ):
        return "tls_error", detail
    if _has_exception_in_chain(exc, socket.gaierror) or any(
        tok in lowered
        for tok in (
            "getaddrinfo failed",
            "name or service not known",
            "nodename nor servname",
            "temporary failure in name resolution",
            "dns",
        )
    ):
        return "dns_failed", detail
    if group == "ocr" or preset == "sidecar":
        return "ocr_not_running", detail
    if group == "local" or is_local_endpoint(base_url):
        return "local_not_running", detail
    return "unknown", detail


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return (response.text or "")[:300]
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("code") or err.get("type") or ""
            return str(msg)[:300]
        if isinstance(err, str):
            return err[:300]
        msg = payload.get("message") or payload.get("detail") or ""
        if msg:
            return str(msg)[:300]
    return (response.text or "")[:300]


def _classify_http_failure(
    response: httpx.Response,
    *,
    group: str,
    preset: str,
    base_url: str,
    is_vision_step: bool,
    secrets_list: Sequence[str],
) -> tuple[str, str, bool | None]:
    status = response.status_code
    raw_msg = _extract_error_message(response)
    detail = _scrub_detail(f"HTTP {status}: {raw_msg}".strip(": "), secrets_list)
    lowered = raw_msg.lower()

    if 300 <= status < 400:
        return "bad_url", _scrub_detail(f"Redirect blocked (HTTP {status})", secrets_list), None
    if status in {401, 403}:
        return "auth_invalid", detail, None
    if status == 402:
        return "quota_exceeded", detail, None
    if status == 429:
        if any(tok in lowered for tok in ("quota", "insufficient", "balance", "billing", "credit")):
            return "quota_exceeded", detail, None
        return "rate_limited", detail, None
    if status == 404:
        if group == "ocr" or preset == "sidecar":
            return "ocr_not_running", detail, None
        if is_vision_step:
            if group == "local" or is_local_endpoint(base_url):
                return "local_model_missing", detail, None
            return "model_not_found", detail, None
        return "bad_url", detail, None
    if status in {400, 422}:
        if is_vision_step and any(
            tok in lowered
            for tok in (
                "vision",
                "image",
                "multimodal",
                "image_url",
                "does not support",
                "not supported",
                "unsupported content",
                "cannot read image",
                "invalid content",
            )
        ):
            return "no_vision", detail, False
        if any(tok in lowered for tok in ("quota", "insufficient", "balance", "billing")):
            return "quota_exceeded", detail, None
        if any(tok in lowered for tok in ("model", "not found", "does not exist")):
            if group == "local" or is_local_endpoint(base_url):
                return "local_model_missing", detail, None
            return "model_not_found", detail, None
        return "unknown", detail, None
    if status >= 500:
        return "server_error", detail, None
    return "unknown", detail, None


def diagnose_vlm_connection(
    *,
    group: str = "cloud",
    preset: str = "custom",
    base_url: str = "",
    model: str = "",
    api_key: str = "",
    probe: str = "vision",
    timeout_sec: float = 15.0,
    transport: httpx.BaseTransport | None = None,
    known_secrets: Sequence[str] = (),
    fingerprint: str = "",
) -> dict[str, Any]:
    """Run plain-language 15s VLM connectivity (+ 32x32 PNG vision) diagnostics."""
    preset_id = (preset or "custom").strip().lower()
    preset_meta = PRESETS_BY_ID.get(preset_id, PRESETS_BY_ID["custom"])
    resolved_group = (group or preset_meta["group"]).strip().lower()
    provider = str(preset_meta["provider"])
    app_name = str(preset_meta.get("app_name") or preset_meta["label"])
    resolved_model = (model or "").strip()
    effective_key = (api_key or "").strip()
    secrets_list = tuple(
        dict.fromkeys([s for s in (*known_secrets, effective_key) if s and s.strip()])
    )

    try:
        validated_url = _validate_http_url(base_url)
    except SettingsValidationError as exc:
        return _diag_response(
            ok=False,
            code="bad_url",
            app_name=app_name,
            model=resolved_model,
            latency_ms=None,
            fingerprint=fingerprint,
            detail_safe=_scrub_detail(str(exc), secrets_list),
        )

    requires_key = bool(preset_meta.get("requires_key", True))
    if preset_id == "custom" and is_local_endpoint(validated_url):
        requires_key = False
    if requires_key and not effective_key and not is_local_endpoint(validated_url):
        return _diag_response(
            ok=False,
            code="auth_invalid",
            app_name=app_name,
            model=resolved_model,
            latency_ms=None,
            fingerprint=fingerprint,
            detail_safe="API key is required for this cloud provider.",
        )

    rec = RecognitionConfig(
        provider=provider,  # type: ignore[arg-type]
        base_url=validated_url,
        model=resolved_model or str(PROVIDER_PRESETS[provider]["model"]),
        api_key=effective_key,
    )
    headers = build_auth_headers(rec)
    clamped_timeout = max(1.0, min(60.0, float(timeout_sec)))
    started = time.perf_counter()

    try:
        with httpx.Client(
            timeout=httpx.Timeout(clamped_timeout),
            follow_redirects=False,
            headers=headers,
            transport=transport,
        ) as client:
            if provider == "sidecar":
                root_url = normalize_sidecar_root_url(validated_url)
                resp = client.get(f"{root_url}/health")
                if resp.status_code == 404:
                    resp = client.get(f"{root_url}/v1/models")
                latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                if resp.status_code != 200:
                    code, detail, sup_vis = _classify_http_failure(
                        resp,
                        group=resolved_group,
                        preset=preset_id,
                        base_url=validated_url,
                        is_vision_step=False,
                        secrets_list=secrets_list,
                    )
                    return _diag_response(
                        ok=False,
                        code=code,
                        app_name=app_name,
                        model=rec.model,
                        latency_ms=latency_ms,
                        supports_vision=sup_vis,
                        fingerprint=fingerprint,
                        detail_safe=detail,
                    )
                try:
                    payload = resp.json()
                except ValueError:
                    payload = {}
                if isinstance(payload, dict) and "status" in payload:
                    st = str(payload.get("status") or "").strip().lower()
                    if st not in {"ok", "healthy", "ready"}:
                        return _diag_response(
                            ok=False,
                            code="ocr_not_running",
                            app_name=app_name,
                            model=rec.model,
                            latency_ms=latency_ms,
                            fingerprint=fingerprint,
                            detail_safe=_scrub_detail(
                                f"Unhealthy sidecar status: {st}", secrets_list
                            ),
                        )
                models = _extract_models_from_payload(payload)
                return _diag_response(
                    ok=True,
                    code="ok",
                    app_name=app_name,
                    model=rec.model,
                    latency_ms=latency_ms,
                    model_detected=rec.model,
                    models=models,
                    supports_vision=True,
                    fingerprint=fingerprint,
                )

            models_resp = client.get(f"{validated_url}/models")
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            if models_resp.status_code != 200:
                code, detail, sup_vis = _classify_http_failure(
                    models_resp,
                    group=resolved_group,
                    preset=preset_id,
                    base_url=validated_url,
                    is_vision_step=False,
                    secrets_list=secrets_list,
                )
                return _diag_response(
                    ok=False,
                    code=code,
                    app_name=app_name,
                    model=rec.model,
                    latency_ms=latency_ms,
                    supports_vision=sup_vis,
                    fingerprint=fingerprint,
                    detail_safe=detail,
                )

            try:
                models_payload = models_resp.json()
            except ValueError:
                models_payload = {}
            models = _extract_models_from_payload(models_payload)

            if resolved_model and models and not _model_is_available(resolved_model, models):
                missing_code = (
                    "local_model_missing"
                    if (resolved_group == "local" or is_local_endpoint(validated_url))
                    else "model_not_found"
                )
                return _diag_response(
                    ok=False,
                    code=missing_code,
                    app_name=app_name,
                    model=resolved_model,
                    latency_ms=latency_ms,
                    models=models,
                    fingerprint=fingerprint,
                    detail_safe=f"Model {resolved_model!r} not in /models list",
                )

            if probe != "vision":
                return _diag_response(
                    ok=True,
                    code="ok",
                    app_name=app_name,
                    model=rec.model,
                    latency_ms=latency_ms,
                    model_detected=rec.model,
                    models=models,
                    supports_vision=None,
                    fingerprint=fingerprint,
                )

            vision_body = {
                "model": rec.model,
                "max_tokens": 1,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Reply OK."},
                            {
                                "type": "image_url",
                                "image_url": {"url": _tiny_vision_png_data_uri()},
                            },
                        ],
                    }
                ],
            }
            vision_resp = client.post(
                f"{validated_url}/chat/completions",
                json=vision_body,
            )
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            if vision_resp.status_code != 200:
                code, detail, sup_vis = _classify_http_failure(
                    vision_resp,
                    group=resolved_group,
                    preset=preset_id,
                    base_url=validated_url,
                    is_vision_step=True,
                    secrets_list=secrets_list,
                )
                return _diag_response(
                    ok=False,
                    code=code,
                    app_name=app_name,
                    model=rec.model,
                    latency_ms=latency_ms,
                    models=models,
                    supports_vision=sup_vis,
                    fingerprint=fingerprint,
                    detail_safe=detail,
                )

            return _diag_response(
                ok=True,
                code="ok",
                app_name=app_name,
                model=rec.model,
                latency_ms=latency_ms,
                model_detected=rec.model,
                models=models,
                supports_vision=True,
                fingerprint=fingerprint,
            )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        code, detail = _classify_transport_error(
            exc,
            group=resolved_group,
            preset=preset_id,
            base_url=validated_url,
            secrets_list=secrets_list,
        )
        return _diag_response(
            ok=False,
            code=code,
            app_name=app_name,
            model=rec.model,
            latency_ms=latency_ms,
            fingerprint=fingerprint,
            detail_safe=detail,
        )


__all__ = [
    "PRESETS_BY_ID",
    "STUDIO_PRESETS",
    "SettingsValidationError",
    "StorageValidationError",
    "StudioSettingsStore",
    "clean_reclaimable_cache",
    "diagnose_vlm_connection",
    "inspect_reclaimable_cache",
    "list_storage_drives",
    "mask_key_hint",
    "open_storage_target",
    "validate_and_prepare_dir",
    "vlm_fingerprint",
]
