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
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image

from video_scribe.config import (
    PROVIDER_PRESETS,
    AppConfig,
    PrivacyConfig,
    RecognitionConfig,
    parse_studio_env_key,
    studio_fallback_disabled,
    write_studio_pointer,
)
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.presets import PRESETS_BY_ID, STUDIO_PRESETS
from video_scribe.privacy import (
    PrivacyError,
    PrivacyGateway,
    PrivacyPolicyEngine,
    create_passthrough_sync_client,
)
from video_scribe.recognition.openai_vlm import (
    _model_is_available,
    build_auth_headers,
    is_local_endpoint,
)
from video_scribe.recognition.sidecar import (
    _extract_models_from_payload,
    normalize_sidecar_root_url,
)
from video_scribe.schemas.privacy import ProcessingProfile, RequestPurpose

_is_studio_fallback_disabled = studio_fallback_disabled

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
    for entry in STUDIO_PRESETS:
        if entry.get("group") != "cloud":
            continue
        preset_url = str(entry.get("base_url") or "").strip().rstrip("/").lower()
        if preset_url and norm_url == preset_url:
            return "cloud", str(entry["id"])
    return "cloud", "custom"


def _parse_env_key(env_path: Path) -> str:
    return parse_studio_env_key(env_path, key_name=_ENV_KEY_NAME)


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

    def _publish_pointer(self) -> None:
        """Best-effort pointer update, suppressed in host-isolated CI/test runs."""
        pointer_override = os.environ.get(
            "VIDEO_SCRIBE_STUDIO_POINTER_PATH", ""
        ).strip()
        if pointer_override or not _is_studio_fallback_disabled():
            write_studio_pointer(self._config_dir)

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
            raw_vlm = raw.get("vlm")
            vlm_raw: dict[str, Any] = raw_vlm if isinstance(raw_vlm, dict) else {}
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
            self._publish_pointer()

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
                provider=provider,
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
            raw_vlm = raw.get("vlm")
            prev_vlm: dict[str, Any] = raw_vlm if isinstance(raw_vlm, dict) else {}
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
            self._publish_pointer()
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
            raw_vlm = raw.get("vlm")
            prev_vlm: dict[str, Any] = raw_vlm if isinstance(raw_vlm, dict) else {}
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
    if sys.platform == "win32":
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
    if sys.platform == "win32":
        os.startfile(str(path))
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
    if (
        any(cls.__name__ == "TimeoutException" for cls in type(exc).__mro__)
        or _has_exception_in_chain(exc, TimeoutError)
    ):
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


def _extract_error_message(response: Any) -> str:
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
    response: Any,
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


def _privacy_probe_gateway(config: PrivacyConfig) -> PrivacyGateway:
    """Build a throwaway gateway for policy-checked connectivity probes."""
    from video_scribe.state.store import JobStore

    probe_root = Path(tempfile.mkdtemp(prefix="vs-privacy-probe-"))
    return PrivacyGateway(
        store=JobStore(probe_root),
        config=config,
        policy_engine=PrivacyPolicyEngine(config),
    )


def _diagnose_via_privacy_gateway(
    gateway: PrivacyGateway,
    *,
    validated_url: str,
    rec: RecognitionConfig,
    provider: str,
    preset_id: str,
    resolved_group: str,
    app_name: str,
    probe: str,
    headers: Mapping[str, str],
    clamped_timeout: float,
    secrets_list: Sequence[str],
    fingerprint: str,
    destination_id: str | None,
) -> dict[str, Any]:
    """Connectivity diagnostics routed through the privacy gateway.

    Only GET probes are issued: a vision POST needs an approved outbound
    payload, so privacy mode reports ``supports_vision=None`` instead of
    guessing from an unapproved request.
    """
    started = time.perf_counter()
    if provider == "sidecar":
        root_url = normalize_sidecar_root_url(validated_url)
        resp = gateway.probe(
            f"{root_url}/health",
            model_id=rec.model,
            purpose=RequestPurpose.ENDPOINT_PROBE,
            destination_id=destination_id,
            timeout=clamped_timeout,
            headers=headers,
        )
        if resp.status_code == 404:
            resp = gateway.probe(
                f"{root_url}/v1/models",
                model_id=rec.model,
                purpose=RequestPurpose.ENDPOINT_PROBE,
                destination_id=destination_id,
                timeout=clamped_timeout,
                headers=headers,
            )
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
                    detail_safe=_scrub_detail(f"Unhealthy sidecar status: {st}", secrets_list),
                )
        return _diag_response(
            ok=True,
            code="ok",
            app_name=app_name,
            model=rec.model,
            latency_ms=latency_ms,
            model_detected=rec.model,
            models=_extract_models_from_payload(payload),
            supports_vision=True,
            fingerprint=fingerprint,
        )

    models_resp = gateway.probe(
        f"{validated_url}/models",
        model_id=rec.model,
        purpose=RequestPurpose.ENDPOINT_PROBE,
        destination_id=destination_id,
        timeout=clamped_timeout,
        headers=headers,
    )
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
    if rec.model and models and not _model_is_available(rec.model, models):
        missing_code = (
            "local_model_missing"
            if (resolved_group == "local" or is_local_endpoint(validated_url))
            else "model_not_found"
        )
        return _diag_response(
            ok=False,
            code=missing_code,
            app_name=app_name,
            model=rec.model,
            latency_ms=latency_ms,
            models=models,
            fingerprint=fingerprint,
            detail_safe=f"Model {rec.model!r} not in /models list",
        )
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


def diagnose_vlm_connection(
    *,
    group: str = "cloud",
    preset: str = "custom",
    base_url: str = "",
    model: str = "",
    api_key: str = "",
    probe: str = "vision",
    timeout_sec: float = 15.0,
    transport: Any = None,
    known_secrets: Sequence[str] = (),
    fingerprint: str = "",
    privacy_config: PrivacyConfig | None = None,
    privacy_gateway: PrivacyGateway | None = None,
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

    privacy_enabled = privacy_config is not None and (
        bool(privacy_config.enabled) or privacy_config.mode.value == "offline"
    )
    if privacy_enabled:
        assert privacy_config is not None
        if privacy_config.mode.value == "offline":
            return _diag_response(
                ok=False,
                code="OFFLINE_MODE",
                app_name=app_name,
                model=resolved_model,
                latency_ms=None,
                fingerprint=fingerprint,
                detail_safe="Offline mode forbids all network connectivity checks.",
            )
        if privacy_config.effective_processing_profile == ProcessingProfile.LOCAL_ONLY:
            return _diag_response(
                ok=False,
                code="LOCAL_ONLY",
                app_name=app_name,
                model=resolved_model,
                latency_ms=None,
                fingerprint=fingerprint,
                detail_safe=(
                    "Processing profile local_only forbids external network "
                    "connectivity checks."
                ),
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

    probe_gateway: PrivacyGateway | None = None
    destination_id: str | None = None
    if privacy_enabled:
        assert privacy_config is not None
        probe_gateway = privacy_gateway or _privacy_probe_gateway(privacy_config)
        if probe_gateway.policy_engine.is_offline:
            return _diag_response(
                ok=False,
                code="OFFLINE_MODE",
                app_name=app_name,
                model=resolved_model,
                latency_ms=None,
                fingerprint=fingerprint,
                detail_safe="Offline mode forbids all network connectivity checks.",
            )
        try:
            _, destination = probe_gateway.policy_engine.normalize_and_check_destination(
                validated_url,
                model_id=rec.model or "default",
                purpose=RequestPurpose.ENDPOINT_PROBE,
            )
        except PrivacyError as exc:
            return _diag_response(
                ok=False,
                code="UNAPPROVED_DESTINATION",
                app_name=app_name,
                model=resolved_model,
                latency_ms=None,
                fingerprint=fingerprint,
                detail_safe=_scrub_detail(str(exc), secrets_list),
            )
        destination_id = destination.destination_id
        auth_header = headers.get("Authorization") or headers.get("authorization") or ""
        if auth_header:
            probe_gateway.bind_credential(destination_id, auth_header)

    started = time.perf_counter()

    try:
        if privacy_enabled and probe_gateway is not None:
            return _diagnose_via_privacy_gateway(
                probe_gateway,
                validated_url=validated_url,
                rec=rec,
                provider=provider,
                preset_id=preset_id,
                resolved_group=resolved_group,
                app_name=app_name,
                probe=probe,
                headers=headers,
                clamped_timeout=clamped_timeout,
                secrets_list=secrets_list,
                fingerprint=fingerprint,
                destination_id=destination_id,
            )
        with create_passthrough_sync_client(
            timeout=clamped_timeout,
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
